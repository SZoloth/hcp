import json
import os
import re
import tempfile
import time
import unicodedata
import unittest

from hcp import names
from hcp.model import fold
from hcp.scrub import RULES, Scrubber, protect, privacy

JWT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo4lgOEePzNm0tRgeLezV6ffAt0gun\nVTLw7onLRnrq0/IzW7yWR7QkrmBL7jTKEn5u\n-----END RSA PRIVATE KEY-----"

# (rule name, text holding one planted secret, the planted part that must not survive)
LEAKS = [
    ("anthropic_key", "key sk-ant-api03-" + "A" * 40 + " end", "sk-ant-api03-"),
    ("openai_key", "OPENAI sk-" + "aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3xY5z7A9bC1d" + " end", "aB3dE5fG7hI9"),
    ("openai_key", "sk-proj-" + "Ab1_Cd2-Ef3" * 6, "Ab1_Cd2-Ef3"),
    ("google_key", "gemini AIza" + "SyD-9tSrke72PouQMnMX-a7eZSW0jkFMBWY" + " end", "AIzaSyD"),
    ("github_token", "ghp_" + "b" * 36, "ghp_"),
    ("github_token", "token gho_" + "c1" * 18, "gho_"),
    ("github_token", "ghu_" + "d" * 36 + " ghs_" + "e" * 36 + " ghr_" + "f" * 36, "ghu_"),
    ("github_token", "github_pat_" + "11ABCDEFG0" + "x" * 50, "github_pat_"),
    ("aws_access_key", "id AKIA" + "IOSFODNN7EXAMPLE" + " end", "AKIAIOSFODNN7EXAMPLE"),
    ("aws_access_key", "ASIA" + "ZZZZZZZZZZZZZZZZ", "ASIAZZZZ"),
    ("aws_secret", "aws_secret_access_key=" + "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI"),
    ("slack_token", "xoxb-" + "123456789012-1234567890123-AbCdEfGhIjKlMnOpQrStUvWx", "xoxb-"),
    ("slack_token", "xoxp-" + "123456789012-abcdefghijkl", "xoxp-"),
    ("bearer", "Authorization: Bearer " + "abcDEF1234567890abcDEF1234567890", "abcDEF1234567890"),
    ("bearer", "Authorization: Bearer " + JWT, JWT[:30]),
    ("jwt", "cookie=" + JWT + "; path=/", JWT[:30]),
    ("private_key", "before " + PEM + " after", "MIIEowIBAAKCAQEAu1SU"),
    ("private_key", "-----BEGIN OPENSSH PRIVATE KEY----- b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQ", "b3BlbnNzaC1rZXk"),
    ("url_password", "postgres://app:hunter2hunter2@db.internal:5432/prod", "hunter2hunter2"),
    ("url_password", "redis://:s3cr3tpass@cache:6379", "s3cr3tpass"),
    ("url_password", "connect admin:s3cr3tpass@db.example.com:5432/app", "s3cr3tpass"),
    ("url_password", "https://dana@example.com:s3cr3tpass@x.example.com/r", "s3cr3tpass"),
    # credentials that only the email or phone rule hid, so `privacy off` printed them
    ("url_password", "connect admin:p@ssw0rd@db.example.com:5432/app", "ssw0rd"),
    ("url_password", "connect admin:ab/cd12xy@db.example.com", "cd12xy"),
    ("url_password", "proxy 10234:hunter2@proxy.example.com:8080", "hunter2"),
    ("url_password", "https://tok12345678abc@api.example.com/x", "tok12345678abc"),
    ("cli_password", "sqlplus scott/tiger@db.example.com:1521/orcl", "tiger"),
    ("cli_password", "sqlplus -S scott/tiger@orcl", "tiger"),
    ("secret", "the password is hunter2@example.com", "hunter2"),
    ("secret", "pwd: hunter2@example.com", "hunter2"),
    ("secret", "passcode: 303-555-0142", "555-0142"),
    ("email", "mail jane.doe+work@example.co.uk about it", "jane.doe"),
    ("email", "From: bob@corp.example.com.", "bob@corp"),
    ("secret", "export FOO_API_KEY=abc123def456ghi", "abc123def456ghi"),
    ("secret", 'config {"password": "correct-horse-9"}', "correct-horse-9"),
    ("secret", "client_secret: Zm9vYmFyYmF6MTIz", "Zm9vYmFyYmF6MTIz"),
    ("secret", 'esc \\"auth_token\\": \\"tok_live_51Habcdef\\"', "tok_live_51Habcdef"),
    ("secret", "DB_PASSWORD='p@ssw0rd!'", "p@ssw0rd"),
    ("secret", "PASSWORD=abc12", "abc12"),
    ("secret", "export DB_PASS_TOKEN=a1b2", "a1b2"),
    ("aws_secret", "aws_secret_access_key wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI"),
    ("aws_secret", "AWS_SECRET_ACCESS_KEY = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI"),
    ("aws_secret", "AWS_SECRET_ACCESS_KEY: wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI"),
    ("slack_token", "xapp-1-A0123456789-1234567890123-abcdef0123456789abcdef", "xapp-1-A0123"),
    ("slack_webhook", "curl -X POST https://hooks.slack.com/services/" + "T00000000/B00000000/" + "X" * 24, "T00000000"),
    ("basic_auth", 'curl -H "Authorization: Basic YWRtaW46aHVudGVyMjAyNg==" https://api.x.io', "YWRtaW46"),
    ("basic_auth", "authorization: basic QWxhZGRpbjpvcGVuIHNlc2FtZQ", "QWxhZGRpbjpvcGVu"),
    ("cli_password", "curl -u admin:Hunter2Hunter2 https://api.x.io/v1", "Hunter2Hunter2"),
    ("cli_password", "curl -sS --user svc:pa55w0rd https://api.x.io/v1", "pa55w0rd"),
    ("cli_password", "curl --user='svc:pa55 w0rd' https://x.io", "pa55 w0rd"),
    ("cli_password", "mysql --host db --password Hunter2xyz -u root", "Hunter2xyz"),
    ("cli_password", "tool --password=Hunter2xyz run", "Hunter2xyz"),
    ("cli_password", "tool --password 'two words' run", "two words"),
    ("cli_password", "mysql -u root -pHunter2xyz mydb", "Hunter2xyz"),
    ("stripe_key", "sk_live_" + "51HqLyjWDarjtT1zdp7dcXYZ", "51HqLyjWDarjtT1z"),
    ("stripe_key", "sk_test_" + "4eC39HqLyjWDarjtT1zdp7dc", "4eC39HqLyjW"),
    ("stripe_key", "rk_live_" + "4eC39HqLyjWDarjtT1zdp7dc", "4eC39HqLyjW"),
    ("gitlab_token", "glpat-" + "xY7aB9cD1eF3gH5iJ7kL", "glpat-xY7a"),
    ("npm_token", "//registry.npmjs.org/:_authToken=npm_" + "aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3xY5", "npm_aB3d"),
    ("huggingface_token", "HF hf_" + "aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3x", "hf_aB3d"),
    ("google_oauth", "token ya29." + "a0AfH6SMBx3j7Q9kLmN0pQrStUvWxYz1234567890", "ya29.a0AfH6"),
    ("url_password", "postgres://app:p@ss1234@db.internal:5432/x", "ss1234"),
    ("jwt", "cut eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhbGljZUBleC5jb20iLCJyb2xlIjoiYWRtaW4ifQ end", "eyJzdWIiOiJhbGljZUBleC5jb20i"),
    ("jwt", "cut eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhbGljZUBleC5jb20iLCJyb2xlIjoiYWRt…", "eyJzdWIiOiJhbGljZUBleC5jb20i"),
    ("jwt", "cut eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhbGljZUBleC5jb20iLCJyb2xlIjoiYWRtaW4ifQ.", "eyJzdWIiOiJhbGljZUBleC5jb20i"),
]

# Found by the adversarial review: every one of these came through v0.3 unchanged.
OPAQUE = "Ab3dEf6hIj9kLm2nOp5qRs8t"
HEX = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"
LEAKS += [
    ("jwt", "jwe eyJhbGciOiJSU0EtT0FFUCJ9." + ".".join([OPAQUE] * 4), OPAQUE),
    ("url_secret", "GET https://b.s3.amazonaws.com/x?X-Amz-Date=1&X-Amz-Signature=" + HEX, HEX),
    ("url_secret", "https://x.blob.core.windows.net/c?sv=2022&sig=" + OPAQUE + "%2B%3D&se=1", OPAQUE),
    ("url_secret", "http://localhost/cb?code=" + OPAQUE + "&state=1", OPAQUE),
    ("url_secret", "https://maps.x.com/js?key=" + OPAQUE + "&v=3", OPAQUE),
    ("cookie", "Cookie: theme=dark; sessionid=" + OPAQUE, OPAQUE),
    ("cookie", "set-cookie: connect.sid=s%3A" + OPAQUE + "; Path=/", OPAQUE),
    ("auth_header", "Authorization: Token " + HEX, HEX),
    ("auth_header", "Authorization: " + HEX, HEX),
    ("auth_header", "Authorization: Bearer abcdefghijklmnopqrstuvwxyz", "abcdefghijklmnopqrstuvwxyz"),
    ("basic_auth", "curl -H 'Basic dXNlcjpwYXNzd29yZDEyMw=='", "dXNlcjpwYXNzd29yZDEyMw"),
    ("bearer", "bearer: " + OPAQUE, OPAQUE),
    ("bearer", '"Bearer" "' + OPAQUE + '"', OPAQUE),
    ("bearer", "x?h=Bearer%20" + OPAQUE, OPAQUE),
    ("private_key", "Q2F0c0FuZERvZ3NBbmRCaXJkc0FuZEZpc2g3 abcd -----END PRIVATE KEY-----", "Q2F0c0FuZERvZ3"),
    ("private_key", "read MIIEpAIBAAKCAQEA" + OPAQUE * 3, OPAQUE),
    ("private_key", "---- BEGIN SSH2 ENCRYPTED PRIVATE KEY ----\nP2/56wAAAgIAAAAmZGw\n---- END SSH2 ENCRYPTED PRIVATE KEY ----", "P2/56wAAAg"),
    ("private_key", "Private-Lines: 14\nAAABAQCpT3Qe9sXyZ1kLmNoPqRsTuVwXyZabcdef0123456789ABCDEF01234567", "AAABAQCpT3"),
    ("secret", 'password = "correct horse battery"', "horse battery"),
    ("secret", '{"password": "hunter two 22"}', "two 22"),
    ("secret", "password: abc12", "abc12"),
    ("secret", "Server=x;Uid=sa;Pwd=Hunter2!;", "Hunter2"),
    ("url_password", "postgres://u:pa/ss@db/x", "pa/ss"),
    ("url_password", "https://" + HEX + "@github.com/x/y", HEX),
    ("webhook", "https://discord.com/api/webhooks/123456789012345678/" + OPAQUE * 2, OPAQUE),
    ("bot_token", "https://api.telegram.org/bot123456789:AA" + OPAQUE + "Ab3dEf6hI/getMe", OPAQUE),
    ("api_key", "SK" + HEX, HEX),
    ("cli_password", "tool --token " + OPAQUE + " run", OPAQUE),
    ("cli_password", "vault login -token=" + OPAQUE, OPAQUE),
    ("cli_password", "tool --api-key " + OPAQUE, OPAQUE),
    ("cli_password", "docker login -u me -p " + OPAQUE, OPAQUE),
    ("cli_password", "machine x login bob password " + OPAQUE, OPAQUE),
    ("anthropic_key", "sk-ant-\u200b" + OPAQUE, OPAQUE),
    ("secret", "DB_PASS=Hunter2x9 ./run", "Hunter2x9"),
    ("secret", "MYSQL_PWD=Hunter2x9 mysql", "Hunter2x9"),
    ("cli_password", "mysql -u root -p'Hunter2x!' db", "Hunter2x"),
    ("cli_password", "curl -uadmin:Hunter2x https://x.io", "Hunter2x"),
    ("cli_password", "curl -su admin:Hunter2x https://x.io", "Hunter2x"),
    ("cli_password", "curl --proxy-user admin:Hunter2x https://x.io", "Hunter2x"),
    ("cli_password", "curl 'https://x.io/a?b=1&c=2' -u admin:Hunter2x", "Hunter2x"),
    ("email", "from jos\u00e9@example.com", "@example"),
] + [("api_key", prefix + (HEX if prefix in ("dapi", "shpat_", "sbp_") else OPAQUE * 2), OPAQUE if prefix not in ("dapi", "shpat_", "sbp_") else HEX)
     for prefix in ("sk-or-v1-", "gsk_", "xai-", "SG.", "dop_v1_", "pypi-", "shpat_", "lin_api_", "vcp_", "ntn_", "figd_", "dapi",
                    "sbp_", "hvs.", "pplx-", "dp.pt.", "tskey-auth-", "dckr_pat_", "whsec_", "AGE-SECRET-KEY-1")]

# Found by the 0.7.2 review: every one of these came through unchanged. Prefixes stand apart from the values, so no scanner takes them for keys.
_MIX, _HEX48, _UUID = OPAQUE * 2, (HEX * 3)[:48], "1a2b3c4d-1111-2222-3333-abcdefabcde7"
LEAKS += [("api_key", "use " + prefix + value + " now", value) for prefix, value in (
    ("sb_secret_", _MIX), ("cfut_", _MIX), ("cfat_", _MIX), ("sntrys_", _MIX), ("sntryu_", HEX * 2), ("PMAK-", HEX), ("NRAK-", OPAQUE.upper() + "XY7"),
    ("HRKU-", _MIX), ("pscale_tkn_", _MIX), ("pscale_pw_", _MIX), ("gldt-", OPAQUE), ("glrt-", OPAQUE), ("lsv2_pt_", HEX), ("tvly-dev-", OPAQUE),
    ("napi_", _MIX), ("rnd_", OPAQUE), ("nfp_", _MIX), ("pcsk_", _MIX), ("rubygems_", _HEX48), ("e2b_", HEX), ("jina_", _MIX), ("phx_", _MIX),
    ("GOCSPX-", OPAQUE), ("ATATT3", _MIX), ("sk-None-", _MIX), ("sk_", _HEX48), ("key_", HEX * 2), ("fc-", HEX), ("key-", HEX),
    ("re_Ab3dEf6h_", OPAQUE), ("secret_", _MIX), ("cio", (_MIX)[:32]), ("pa-", _MIX), ("EAAA", _MIX), ("1//0g", _MIX), ("fm2_", _MIX),
    ("abc8Q~", (_MIX)[:34]), ("glc_eyJ", _MIX), ("ops_eyJ", _MIX), ("sk.eyJ1Ijoi", OPAQUE + "." + OPAQUE), ("prod:happy-dog-123|", _MIX))]
LEAKS += [("api_key", HEX + "-us21", HEX), ("api_key", "pat" + "Ab3dEf6hIj9kLm." + HEX * 2, HEX), ("api_key", "pat-na1-" + _UUID, _UUID),
          ("slack_token", "xoxd-" + _MIX, _MIX)]
LEAKS += [("secret", text, planted) for text, planted in (
    ("FAL_KEY=" + _UUID + ":" + HEX, HEX), ("RAILS_MASTER_KEY=" + HEX, HEX), ("export ENCRYPTION_KEY='" + OPAQUE + "'", OPAQUE),
    ("AccountName=acme;AccountKey=" + OPAQUE + "==;EndpointSuffix=core.windows.net", OPAQUE), ('{"encryptionKey": "' + OPAQUE + '"}', OPAQUE),
    ("master_key: " + HEX, HEX), ("GHOST_KEY=" + HEX, HEX), ("CLOUDFLARE_API_KEY " + HEX, HEX), ("the auth token is " + HEX, HEX),
    ("auth: { user: 'bot', pass: 'x7Kp29qLmZ' }", "x7Kp29qLmZ"), ('{"password": "swordfish"}', "swordfish"))]

LEAKS += [("phone", "ring " + number + ", then wait", number) for number in (
    "303-555-0142", "(303) 555-0142", "(303)555-0142", "(303)5550142", "303.555.0142", "303 555 0142", "303-5550142",
    "1-303-555-0142", "+1 303 555 0142", "+1 (303) 555-0142", "+13035550142", "1-8005550142", "303\u2011555\u20110142",
    "303-555-0142 x12", "+44 20 7946 0958", "+442079460958", "+447911 123456", "+33 6 12 34 56 78",
    "\u0663\u0660\u0663-\u0665\u0665\u0665-\u0660\u0661\u0664\u0662")]
LEAKS += [("phone", label + "3035550142 today", "3035550142") for label in (
    "phone: ", "Phone number is ", "tel:", '{"phone": "', '{\\"mobile\\": \\"', "userPhone=", "phone_number=", "call me at ", "fax #")]

# Text that looks a little like a secret but is ordinary and must come through byte for byte.
CLEAN = [
    "Refactor the parser and add retry logic around the sync client.",
    "commit 9fceb02d0ae598e95dc970b74767f19372d61af8 on main",
    "short sha a3f9c21b7d04 and 7 chars c638ecd",
    "uuid 123e4567-e89b-12d3-a456-426614174000 is the session",
    "edit src/hcp/scrub.py and tests/test_scrub.py",
    "path /opt/homebrew/bin/python3 and ./relative/dir/file.txt and https://example.com/home/page",
    "the risk-assessment-framework-document and a disk-usage-monitoring-service",
    "task-runner-configuration-manager-service is a slug",
    "max_tokens: 450 and context_tokens=182000 and tokens=123456",
    "password: required, token: optional, secret: none",
    "api_key=$OPENAI_API_KEY and token=${GITHUB_TOKEN} and secret=<your-secret>",
    "token = tokenizer.next() and password = get_password()",
    "the bearer of bad news, Bearer authentication-mechanism",
    "Authorization header is missing",
    "git@github.com:org/repo.git and ssh://git@host/repo and http://localhost:3000/a@b",
    "user@host and @types/node and lodash@4.17.21 and pkg@1.2.3 and @decorator",
    "git@github.com:org/repo.git and git clone git@gitlab.com:team/app.git",
    "AKIA is a prefix, and AKIAshort",
    "eyJ is how base64 JSON starts",
    "sk-learn and sk-ant and ask-me-anything-about-everything",
    "-----BEGIN is how a PEM block starts",
    "PASSWORD=$DB_PASS and PASSWORD=${DB_PASS} and password=<your-password> and secret=*** and token=xxxx",
    "secret=true and password=none and max_tokens=100 and token_count=1024",
    "aws secret access key rotation, aws_secret_access_key is required, AWS_SECRET_ACCESS_KEY=$KEY",
    "Authorization: Basic Authentication and authorization: basic realm and Authorization: Basic",
    "see https://hooks.slack.com/services and https://slack.com/help/articles/hooks and xapp- prefix",
    "pk_live_" + "51HqLyjWDarjtT1zdp7dcXYZ is public, sk_live_short and rk_test_",
    "glpat-short, npm_config_cache, npm_package_name_x, hf_hub_download, hf_short, ya29.short",
    "curl -u $USER:$PASS https://x.io and git push -u origin main and docker run -u 1000:1000 img",
    "curl -u admin:$PASSWORD https://x.io and curl -u admin https://x.io and curl --user-agent x https://x.io",
    "tool --password-stdin and tool --password-file ./pw and tool --password $PW and tool --password --next",
    "mysql -u root -p mydb and ssh -p 8080 host and docker run -p 8080:80 nginx and nc -p8080 host",
    "docker run --name mysql -p3306:3306 mysql:8 and mysql -h db -P3306",
    "a.b.c and eyJ is how base64 JSON starts and eyJhbGciOiJIUzI1NiJ9 alone and x.eyJ.y",
    "http://host:8080/path?e=a&n=b#x@y and http://host:8080/a@b and https://example.com:443/x and ssh://git@host:2222/r",
    "ghp is short and ghp_short",
    "~/projects/hcp and ~ and /Users and /home",
    "{\"recent_intents\":[\"fix it\"],\"next_action\":\"Continue: ship\"}",
    "pypi-publish-workflow-for-releases and xai-grok-pager-render and hvs. and SG.",
    "sort --key=2 and ?key=name and ?code=ECONNREFUSED and error code=E0308 and state=open&code=200",
    "cookie: SameSite=Lax is missing, set the Cookie header, cookie=yes; Path=/",
    '{"password": "is required"} and password: string and tokens: 120k used and --token limit and --secret NAME',
    "PWD=/srv/app make and pwd = getcwd and pass = 1200 fail = 1000",
    "redis://cache:6379/0 and mongodb://db:27017/app and http://[::1]:8080/x",
    "basic understanding, Basic YWJjZGVmZ2hpamts, bearer: authentication-mechanism",
    # the start of a vendor key, in names that are not keys
    "re_compile_pattern_v2_groups and secret_santa_2026_list and key_from_user_id_1024 and sk_buff_alloc_v2 and rnd_seed_42",
    "napi_threadsafe_function_v8 and pul-request-template and phs_model_config_v2 and jina_embeddings_v3_base_multilingual",
    "rnd_state_checkpoint_v2_final and api_org_settings_page_v2_index and sm_pat_ and SG_1 and pul-9 and glft-notes",
    "PUBLIC_KEY=" + OPAQUE + " and CACHE_KEY=linux-x64-node22-abc123 and S3_KEY=uploads/2026/12/report7.pdf and PRIMARY_KEY=order_id_2026_v2_abc",
    "refresh token rotate_refresh_token_v2 and auth token src/middleware/auth_v2 and access token validate-access-token-2026",
    "API_KEY is not set, set FAL_KEY=$FAL_KEY and STRIPE_KEY=<your-key-goes-here-123> and the auth token expired",
    '{"password": "string"} and "password": "Password" and pass: \'yes\' and pass: 12 and "pass": "tests"',
    "MIIT and MII and --token $GH_TOKEN and --api-key=<key> and docker login -u me",
    # numbers that are not phone numbers
    "+22-12-2026 09:30 deploy and +31.12.2026 23:59 and 2026-02-01 214530-0500 and 093000-0800",
    "+202612220930 and +2026-12-22 1030 deploy and tool_call=3035550142 and call 3035550142ab",
    "ts 1700000000 and 1767607200123 and exp=1767607200 and 2345678901 rows and id 3035550142",
    "2026-12-22T03:45:36.000Z and 2026-12-22 10:30:45.303 and 20261222-303-555-0142",
    "session 22222222-2222-4222-8222-222222222222 and 9f3c1a2b-4d5e-4303-a303-5550142b7c8d and aa11-b303-5550142c9d0e",
    "listening on 127.0.0.1:8080, 192.168.100.2000 and 10.0.0.1:5432 and localhost:3000",
    "src/app.py:303:55 and app.ts(303,55): error TS2345 and lines 303-555 and @@ -303,555 +303,555 @@",
    "chrome 143.0.7499.109 and v300.250.1024 and python 3.13.1 and 0.303.555.0142 and node 22.12.0",
    "input_tokens 9000 output 300 cache 182000 and 82% of 200k and 345678 tokens",
    '"GET /x HTTP/1.1" 200 512 4096 and 500 512 4096',
    "sizes 300 250 1024 512 and 12 303 555 1024 and 303 555 1024 77",
    "  342  2893 12345 total and 3 passed, 303 failed in 5551.42s",
    "+1700000000 and +2026122209 and +20261222093000 and +1,234,567 and UTC+0530",
    "area 111-555-0142 and 211-555-0142 and 303-155-0142 are not assignable",
    "card 4111 1111 1111 1111 and sha 3035550142ab and 9fceb02d0ae598e95dc970b74767f19372d61af8",
    "call_id 3035550142 and excel 3035550142 and hotel 3035550142 and phone 1767607200",
    "build 20251103-1234567:AA and /c/Users and /mnt/c/data and src/-home-page/x",
]


def setUpModule():
    privacy(True)   # these tests cover every rule; tests/test_privacy.py covers the setting


def tearDownModule():
    privacy(False)


class Leaks(unittest.TestCase):
    def test_every_pattern_redacts_its_planted_secret(self):
        for name, text, planted in LEAKS:
            with self.subTest(name=name, text=text[:40]):
                s = Scrubber()
                out = s(text)
                self.assertNotIn(planted, out)
                self.assertIn("[REDACTED:%s]" % name, out)
                self.assertGreaterEqual(s.count, 1)

    def test_every_rule_name_is_covered_by_a_leak(self):
        covered = {"home_slug"} | {name for name, _, _ in LEAKS} | {"home", "home_win"}
        self.assertEqual({r.name for r in RULES} - covered, set())

    def test_context_around_a_secret_survives(self):
        out = Scrubber()("run curl -H 'Authorization: Bearer abcDEF1234567890abcDEF1234567890' https://api.example.com now")
        self.assertEqual(out, "run curl -H 'Authorization: Bearer [REDACTED:bearer]' https://api.example.com now")
        out = Scrubber()("postgres://app:hunter2hunter2@db.internal:5432/prod")
        self.assertEqual(out, "postgres://app:[REDACTED:url_password]@db.internal:5432/prod")
        out = Scrubber()('{"password": "correct-horse-9", "user": "bob"}')
        self.assertEqual(out, '{"password": "[REDACTED:secret]", "user": "bob"}')

    def test_url_password_with_an_at_sign_keeps_only_the_host(self):
        out = Scrubber()("postgres://app:p@ss@w0rd!@db.internal:5432/x and mail bob@corp.example.com")
        self.assertEqual(out, "postgres://app:[REDACTED:url_password]@db.internal:5432/x and mail [REDACTED:email]")

    def test_cli_secrets_keep_the_command_around_them(self):
        s = Scrubber()
        self.assertEqual(s("curl -u admin:Hunter2Hunter2 -s https://api.x.io"), "curl -u [REDACTED:cli_password] -s https://api.x.io")
        self.assertEqual(s("tool --password=Hunter2xyz --verbose"), "tool --password=[REDACTED:cli_password] --verbose")
        self.assertEqual(s("mysql -u root -pHunter2xyz mydb"), "mysql -u root -p[REDACTED:cli_password] mydb")
        self.assertEqual(s('curl -H "Authorization: Basic YWRtaW46aHVudGVy" x'), 'curl -H "Authorization: Basic [REDACTED:basic_auth]" x')

    def test_each_match_counts_once(self):
        s = Scrubber()
        s("a sk-ant-api03-" + "A" * 40 + " b ghp_" + "b" * 36 + " c AKIA" + "Q" * 16)
        self.assertEqual(s.count, 3)
        s("clean text")
        self.assertEqual(s.count, 3)

    def test_unterminated_pem_redacts_to_the_end(self):
        out = Scrubber()("see -----BEGIN PRIVATE KEY----- MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7")
        self.assertEqual(out, "see [REDACTED:private_key]")


class Escaped(unittest.TestCase):
    """In JSON text the character before a secret can be the end of an escape: `done\\nghp_...`."""

    ESCAPES = ("\\n", "\\r", "\\t", "\\r\\n", "\\\\n", "\\b", "\\f", "\\u000a", "\\u2028", "\\u001B")

    def test_every_planted_secret_goes_right_after_an_escape(self):
        for name, text, planted in LEAKS:
            for start in {m.start() for r in RULES if r.name == name for m in r.pattern.finditer(text) if r.accept is None or r.accept(m)}:
                if planted in Scrubber()("done\n" + text[start:]):
                    continue   # this match is not the one that takes it
                for escape in self.ESCAPES:
                    with self.subTest(name=name, escape=escape, text=text[start:start + 40]):
                        out = Scrubber()('[{"text":"done' + escape + text[start:])
                        self.assertNotIn(planted, out)
                        self.assertTrue(out.startswith('[{"text":"done' + escape[0]), out)
                        self.assertEqual(Scrubber()(out), out)

    def test_a_home_path_right_after_an_escape_goes(self):
        for escape in self.ESCAPES:
            for path in ("/Users/alice/x", "/home/alice/x", "/mnt/c/Users/alice/x", "C:\\Users\\alice\\x", "/data/alice/x"):
                with self.subTest(escape=escape, path=path):
                    out = Scrubber(home="/data/alice")("see" + escape + path)
                    self.assertNotIn("alice", out)
                    self.assertTrue(out.startswith("see") and out.endswith("~/x"), out)

    def test_a_key_in_a_query_string_goes_when_its_ampersand_is_escaped(self):
        self.assertEqual(Scrubber()("https://x.io/a?b=1\\u0026sig=" + OPAQUE), "https://x.io/a?b=1\\u0026sig=[REDACTED:url_secret]")

    def test_ordinary_words_right_after_an_escape_stay(self):
        for text in CLEAN:
            for escape in self.ESCAPES:
                broken = "done" + escape + text.replace(" and ", " and" + escape)
                with self.subTest(escape=escape, text=text[:50]):
                    self.assertEqual(Scrubber()(broken), broken)

    def test_a_word_that_only_ends_like_an_escape_does_not_start_one(self):
        for text in ("done nsk-" + "a1" * 20, "\\zsk-" + "a1" * 20, "\\u12sk-" + "a1" * 20, "desk-" + "a1" * 20):
            self.assertEqual(Scrubber()(text), text)

    def test_repeats_after_an_escape_take_linear_time(self):
        def took(text):
            start = time.process_time()
            Scrubber()(text)
            return time.process_time() - start
        for unit in ("\\n", "\\u000a", "\\ncurl ", "curl\\n", "\\nmysql -x \"", "\\nsecret_", "\\npassword=\"a ", "\\na:b@", "\\npostgres://a:", "/postgres://a:",
                     "\\nhttps://a:", "\\nC:\\Users\\", "\\n/Users/a", "\\nsk-ant-abcdefgh ", "\\nuser ", "\\neyJabcde.", "\\n303-", "\\nA_", "\\u0026key=a"):
            with self.subTest(unit=unit):
                self.assertLess(took(unit * (120_000 // len(unit))), 4)   # about 0.5 s, and 1.3 s for a text full of keys; a rule that starts over at each repeat takes 10 s


class Folded(unittest.TestCase):
    def test_key_wrapped_across_lines(self):
        text = "token sk-ant-api03-" + "A" * 20 + "\n  " + "B1" * 10 + "\nnext line of prose"
        out = Scrubber()(text)
        self.assertNotIn("AAAA", out)
        self.assertNotIn("B1B1", out)
        self.assertTrue(out.endswith("\nnext line of prose"))

    def test_key_folded_to_one_line_by_whitespace_collapse(self):
        text = "see ghp_" + "a1" * 12 + " " + "Zx9" * 6 + " for details"
        out = Scrubber()(text)
        self.assertNotIn("a1a1", out)
        self.assertNotIn("Zx9Zx9", out)
        self.assertEqual(out, "see [REDACTED:github_token] for details")

    def test_following_words_are_not_swallowed(self):
        out = Scrubber()("key sk-ant-api03-" + "A" * 30 + " then run the tests")
        self.assertEqual(out, "key [REDACTED:anthropic_key] then run the tests")

    def test_two_adjacent_keys_both_redacted(self):
        s = Scrubber()
        out = s("sk-ant-api03-" + "A" * 30 + " ghp_" + "b" * 36)
        self.assertEqual(out, "[REDACTED:anthropic_key] [REDACTED:github_token]")
        self.assertEqual(s.count, 2)

    def test_key_cut_by_truncation_is_still_caught(self):
        out = Scrubber()("leaked sk-ant-api03-AAAAAAAA…")
        self.assertNotIn("sk-ant", out)


class Terminal(unittest.TestCase):
    """Commands print colours. The code ends in a letter, so a key right after it does not look like the start of a word."""

    KEY = "ghp_" + "a1B2c3D4" * 5
    CODES = ("\x1b[31m", "\x1b[0;1;38;5;12m", "\x1b[m\x1b[K", "\x9b1m", "\x1b[2K\x1b[1G", "\x1b[?25l", "\x1b[[A", "\x1b(B", "\x1b7", "\x1bM", "\x1b\x1b[1m",
             "\x1b]0;a title\x07", "\x1b]8;;https://x.io/a\x1b\\", "\x9d0;t\x9c", "\x1bPq#0\x1b\\", "\x1b[3\u200b1m",
             "\\x1b[31m", "\\x1B[0m", "\\u001b[1;31m", "\\u001B[m", "\\033[31m", "\\33[0m", "\\e[1m", "\\\\u001b[32m", "\\u{1b}[1m", "\\x1b(B",
             "\\x1b]0;t\\x07", "\\u001b]8;;https://x.io\\u0007", "\\u001b]8;;https://x.io\\u001b\\\\", "\\x1\x1b[0mb[31m")

    def test_every_planted_secret_goes_right_after_a_code(self):
        for name, text, planted in LEAKS:
            for start in {m.start() for r in RULES if r.name == name for m in r.pattern.finditer(text) if r.accept is None or r.accept(m)}:
                if planted in Scrubber()("done\n" + text[start:]):
                    continue   # this match is not the one that takes it
                for code in self.CODES:
                    with self.subTest(name=name, code=code, text=text[start:start + 40]):
                        out = Scrubber()("- " + code + text[start:])
                        self.assertNotIn(planted, out)
                        self.assertEqual(Scrubber()(out), out)

    def test_a_code_inside_a_key_does_not_split_it(self):
        for code in self.CODES:
            for at in (1, 3, 4, 5, 20, len(self.KEY) - 1):
                with self.subTest(code=code, at=at):
                    self.assertEqual(Scrubber()("see " + self.KEY[:at] + code + self.KEY[at:] + code + " ok"), "see [REDACTED:github_token] ok")

    def test_a_word_joined_to_a_key_by_a_code_does_not_hide_it(self):
        jwt = JWT.replace(".", ".\x1b[0m\x1b[1m")
        for text, secret in (("done%s" + self.KEY, "a1B2"), ("done%sAKIAIOSFODNN7EXAMPLE", "AKIA"), ("done%s/Users/alice/x", "alice"), ("see%sC:\\Users\\alice\\x", "alice"),
                             ("x%sFAL_KEY=" + OPAQUE, OPAQUE), ("x%sBearer abcDEF1234567890abcDEF", "abcDEF"), ("x%s" + jwt, "eyJ"),
                             ("x%smysql -u root -pHunter2xyz db", "Hunter2")):
            for code in self.CODES + ("\x00", "\u200b", "\x07"):
                with self.subTest(text=text[:20], code=code):
                    out = Scrubber()(text % code)
                    self.assertNotIn(secret, out)
                    self.assertEqual(Scrubber()(out), out)

    def test_a_code_after_a_secret_does_not_join_it_to_the_next_word(self):
        self.addCleanup(protect, ())
        protect(["Dana Whitfield"])
        for secret in ("AKIAIOSFODNN7EXAMPLE", "SK" + "0a1b2c3d" * 4, "key-" + "0a1b2c3d" * 4, self.KEY, "Dana Whitfield", "303-555-0142"):
            for code in self.CODES + ("\x00", "\u200b"):
                for text in ("see " + secret + code + "Error 7", "see " + secret + code + "7 left", "x" + code + secret + code + "Error"):
                    with self.subTest(text=text):
                        self.assertNotIn(secret, Scrubber()(text))
                        self.assertNotIn(secret, Scrubber()(fold(text)))
        self.assertNotIn("a1B2", Scrubber()("done\x1b[1mgh\x1b[0mp_" + self.KEY[4:]))

    def test_any_mix_of_codes_and_keys(self):
        import random
        rnd = random.Random(7)
        codes = self.CODES + ("\u200b", "\x00")
        bits = codes + ("done", " ", "ok:", "token=", "\n", "- ", "src/app.py", "Error: ", "(", ")", "\\n", "x")
        for _ in range(3000):
            key = rnd.choice((self.KEY, "sk-ant-api03-" + "Zx9Qw8" * 6, "AKIAIOSFODNN7EXAMPLE", "npm_" + "a1B2" * 9))
            split = key
            for at in sorted(rnd.sample(range(5, len(key)), rnd.randint(0, 2)), reverse=True):
                split = split[:at] + rnd.choice(codes[:12]) + split[at:]
            text = "".join(rnd.choice(bits) for _ in range(rnd.randint(0, 4))) + rnd.choice(codes) + split + rnd.choice(codes) + rnd.choice(bits) + rnd.choice(bits)
            out = Scrubber()(text)
            self.assertFalse([p for p in (key[8:16], key[-8:]) if p in out], (text, out))
            self.assertEqual(Scrubber()(out), out, repr(text))

    def test_a_code_cut_short_or_without_its_escape_does_not_hide_a_key(self):
        for before in ("[31m", "a[0m", "^[[1;32m", "\x1b", "\x1b[", "\x1b[31", "\x1b]", "\x1b]0;", "\x1bP", "x\x1b]0;C:\\dev\x07", "\\x1b", "\\x07", "\\033", "\\x00"):
            for key in (self.KEY, "AKIAIOSFODNN7EXAMPLE", "npm_" + "a1B2" * 9):
                with self.subTest(before=before, key=key[:5]):
                    self.assertNotIn(key[4:], Scrubber()(before + key))

    def test_only_the_code_goes(self):
        for text, want in (("\x1b[1mPASS\x1b[22m src/\x1b[32mapp.py\x1b[0m:3", "PASS src/app.py:3"), ("\x1b]8;;https://x.io\x07link\x1b]8;;\x07 text", "link text"),
                           ("printf '\\033[31mred\\033[0m'", "printf 'red'"), ("a\x1b]0;never closed\nnext line", "a0;never closed\nnext line")):
            with self.subTest(text=text):
                self.assertEqual(Scrubber()(text), want)
                self.assertEqual(fold(text), fold(want))
        for text in ("m[0m-9] and x[1] and C:\\env\\x and \\d+ and [31m] and a\\u0041b", "re.compile(r'\\x1b\\[[0-9;]*m')", "ESC = '\\x1b'", "if c == '\\x1b' or c == 'q':", "C:\\eMail\\x"):
            self.assertEqual(Scrubber()(text), text)

    def test_hostile_codes_take_linear_time(self):
        for unit in ("\x1b", "\x1b[", "\x1b[3", "\x1b]", "\x1b]0;a ", "\x9d", "\x9b", "\x1bP\\", "\\", "\\x1b", "\\x1b[", "\\x1b]", "\\x1b]a", "\x1b[0m", "\x1b[0mghp_", "[", "[1", "[0m",
                     "\\x1\x1b[0mb", "\x07", "\u200b", "a\u200b", "\\e[0m"):
            start = time.process_time()
            Scrubber()(unit * (200_000 // len(unit)))
            with self.subTest(unit=unit):
                self.assertLess(time.process_time() - start, 6)


class EscapedBreaks(unittest.TestCase):
    """In JSON text a key's own line breaks are written as a backslash and "n"."""

    BREAKS = ("\\n", "\\r\\n", "\\\\n", "\\n  ")
    LINES = ["MHcCAQEEIBx7Kp29qLmZ0t3Vw8Yb1Nc5Rd6Sf4Tg2Uh9Vj3Wk1Xl", "8Zm0Bq7Cr5Ds3Et1Fu9Gv7Hw5Ix3Jy1Kz9La7Mb5Nc3Od1Pe9Qf7", "Rg5Sh3Ti1Uj9"]

    def test_a_key_wrapped_at_an_escaped_line_break(self):
        for br in self.BREAKS:
            with self.subTest(br=br):
                self.assertEqual(Scrubber()('{"k":"sk-ant-api03-' + "A" * 20 + br + "B1" * 10 + br + 'next line of prose"}'),
                                 '{"k":"[REDACTED:anthropic_key]' + br + 'next line of prose"}')

    def test_names_after_a_key_and_an_escaped_line_break_stay(self):
        for after in ("test_login_expiry_2026_12", "DatabaseConnectionError", "integration-tests-run-42", "ghp is next"):
            text = "[REDACTED:github_token]\\n" + after
            self.assertEqual(Scrubber()("ghp_" + "a1" * 18 + "\\n" + after), text)

    def test_putty_key(self):
        for br in self.BREAKS:
            with self.subTest(br=br):
                out = Scrubber()("Private-Lines: 2" + br + br.join(self.LINES[:2]) + br + "Private-MAC: 0a")
                self.assertTrue(out.startswith("Private-Lines: 2" + br + "[REDACTED:private_key]") and out.endswith("Private-MAC: 0a"), out)
                self.assertFalse([ln for ln in self.LINES[:2] if ln[:12] in out or ln[-12:] in out], out)

    def test_a_key_body_with_only_its_end_line(self):
        for br in self.BREAKS + ("\n", "\r\n", "\n\n"):
            with self.subTest(br=br):
                self.assertEqual(Scrubber()('"see' + br + br.join(self.LINES + ["-----END EC PRIVATE KEY-----"]) + br + 'done"'),
                                 '"see' + br + "[REDACTED:private_key]" + br + 'done"')

    def test_long_words_without_an_end_line_stay(self):
        for text in ("\\n".join(self.LINES), "InternationalizationConfiguration\\nAnotherLongIdentifierHere\\n----- END of the list"):
            self.assertEqual(Scrubber()(text), text)

    def test_long_bodies_take_linear_time(self):
        line = "x7Kp2ABCDEFGHIJKLMNOP"
        for unit in (line + "\\n", line + "\n", line + "  ", line + "\\r\\n", line + "\\n\\n", line + "\\nab\\n", "Private-Lines: 1\\n" + line, "a1" * 8 + "\\", "sk-ant-abcdefgh\\n" + line + "\\n"):
            start = time.process_time()
            Scrubber()(unit * (200_000 // len(unit)))
            with self.subTest(unit=unit):
                self.assertLess(time.process_time() - start, 6)


class Homes(unittest.TestCase):
    def test_user_dirs_become_tilde(self):
        s = Scrubber()
        self.assertEqual(s("/Users/alice/secret-project/x.py"), "~/secret-project/x.py")
        self.assertEqual(s("/home/bob/.config/x"), "~/.config/x")
        self.assertEqual(s("C:\\Users\\Carol\\proj\\x.py"), "~/proj\\x.py")
        self.assertEqual(s("C:\\\\Users\\\\Carol\\\\x"), "~/x")
        self.assertEqual(s("cd /Users/alice && ls /home/bob"), "cd ~ && ls ~")
        self.assertEqual(s.count, 6)

    def test_homes_in_other_spellings(self):
        for text, want in (("/mnt/c/Users/Alice/x", "~/x"), ("/c/Users/Alice/x", "~/x"), ("C:/Users/Alice/x", "~/x"),
                           ("C:\\Users\\Alice Smith\\x", "~/x"), ("C:\\Users\\Jos\u00e9\\x", "~/x"), ("/var/home/alice/x", "~/x"),
                           ("\\\\srv\\Users\\Alice\\x", "~/x"), ("C:\\Documents and Settings\\Alice\\x", "~/x"),
                           ("/Users/jos\u00e9/x", "~/x"), ("~/.claude/projects/-Users-alice-code/x.jsonl", "~/.claude/projects/-~-code/x.jsonl")):
            with self.subTest(text=text):
                self.assertEqual(Scrubber()(text), want)
                self.assertEqual(Scrubber()(want), want)

    def test_actual_home_becomes_tilde_wherever_it_lives(self):
        s = Scrubber(home="/data/teams/zed")
        self.assertEqual(s("/data/teams/zed/proj/a.py and /data/teams/zed"), "~/proj/a.py and ~")
        self.assertEqual(s("/data/teams/zedd/x"), "/data/teams/zedd/x")

    def test_home_with_trailing_slash_and_degenerate_homes(self):
        self.assertEqual(Scrubber(home="/root/")("/root/x"), "~/x")
        for home in ("", "/", None, "~"):
            self.assertEqual(Scrubber(home=home)("/opt/x"), "/opt/x")

    def test_urls_with_a_home_segment_are_left_alone(self):
        text = "https://example.com/home/page and https://x.io/Users/list"
        self.assertEqual(Scrubber()(text), text)


class Properties(unittest.TestCase):
    def test_no_false_positives(self):
        for text in CLEAN:
            with self.subTest(text=text[:50]):
                s = Scrubber()
                self.assertEqual(s(text), text)
                self.assertEqual(s.count, 0)

    def test_idempotent(self):
        corpus = [t for _, t, _ in LEAKS] + CLEAN + ["/Users/alice/x sk-ant-api03-" + "A" * 40 + "\nB1B1B1B1B1B1B1B1B1"]
        for text in corpus:
            with self.subTest(text=text[:50]):
                once = Scrubber(home="/Users/alice")(text)
                again = Scrubber(home="/Users/alice")
                self.assertEqual(again(once), once)
                self.assertEqual(again.count, 0)

    def test_deterministic(self):
        text = " ".join(t for _, t, _ in LEAKS)
        self.assertEqual(Scrubber()(text), Scrubber()(text))

    def test_empty_and_long_input(self):
        s = Scrubber()
        self.assertEqual(s(""), "")
        blob = "ab12" * 50000
        self.assertEqual(s(blob), blob)
        self.assertEqual(s.count, 0)


class Walk(unittest.TestCase):
    def test_walk_scrubs_values_not_keys_and_copies(self):
        secret = "ghp_" + "b" * 36
        src = {secret: [secret, {"k": "/Users/alice/x", "n": 3, "ok": True, "none": None}], "t": (secret,)}
        s = Scrubber()
        out = s.walk(src)
        self.assertEqual(out, {secret: ["[REDACTED:github_token]", {"k": "~/x", "n": 3, "ok": True, "none": None}],
                               "t": ["[REDACTED:github_token]"]})
        self.assertEqual(src[secret][0], secret)
        self.assertEqual(s.count, 3)
        self.assertIsNot(out[secret], src[secret])


class Names(unittest.TestCase):
    """Names come from the user's file. Every one here is invented."""

    LIST = ["Dana Whitfield", "Ana", "Ana Quillby", "Quillby Doe", "Jos\u00e9 N\u00fa\u00f1ez", "Zorblax", "$ecret Co", "name", "redacted"]

    def setUp(self):
        self.addCleanup(protect, ())
        protect(self.LIST)

    def test_a_name_goes_however_it_is_written(self):
        for text, want in (
                ("for Dana Whitfield, now", "for [REDACTED:name], now"),
                ("DANA WHITFIELD's refund", "[REDACTED:name]'s refund"),
                ("dana  whitfield / dana.whitfield / dana-whitfield / DanaWhitfield", " / ".join(["[REDACTED:name]"] * 4)),
                ("src/dana_whitfield_refund.csv", "src/[REDACTED:name]_refund.csv"),
                ("Jos\u00e9 N\u00fa\u00f1ez", "[REDACTED:name]"),
                (unicodedata.normalize("NFD", "JOS\u00c9 N\u00da\u00d1EZ"), "[REDACTED:name]"),
                ("Dana\u200b Whitfield", "[REDACTED:name]"),
                ("pay $ecret Co today", "pay [REDACTED:name] today"),
                ("x$ecret Co", "x[REDACTED:name]")):
            with self.subTest(text=text):
                self.assertEqual(Scrubber()(text), want)

    def test_curly_apostrophes_and_unicode_hyphens_match_the_plain_ones(self):
        for listed, written in (("Sean O'Brien", "Sean O\u2019Brien"), ("Sean O\u2019Brien", "Sean O'Brien"),
                                ("Smith-Jones", "Smith\u2011Jones"), ("Smith\u2010Jones", "smith-jones"),
                                ("'t Hooft", "\u2018t Hooft")):
            with self.subTest(listed=listed, written=written):
                protect([listed])
                self.assertEqual(Scrubber()("ask %s today" % written), "ask [REDACTED:name] today")

    def test_overlapping_names_leave_nothing_behind(self):
        s = Scrubber()
        self.assertEqual(s("Ana Quillby Doe left"), "[REDACTED:name] left")
        self.assertEqual(s.count, 1)

    def test_hard_places(self):
        protect(self.LIST + ["\u7530\u4e2d\u592a\u90ce", "Van Der Berg", "Vanderberg Li", "Ed"])
        for text, want in (
                ("~/.claude/projects/-Users-dana-whitfield-code", "~/.claude/projects/-~-code"),
                ("token=Dana Whitfield ok", "token=[REDACTED:secret] ok"),
                ("Dana Whitfield@example.com", "[REDACTED:email]"),
                ("Dana Whitfield_token=abc12345", "[REDACTED:name]_token=[REDACTED:secret]"),
                ("printf 'Hi\\nDana Whitfield'", "printf 'Hi\\n[REDACTED:name]'"),
                ("Hi\\u000aDana Whitfield", "Hi\\u000a[REDACTED:name]"),
                ("\u7530\u4e2d\u592a\u90ce\u3055\u3093\u306b\u96fb\u8a71", "[REDACTED:name]\u3055\u3093\u306b\u96fb\u8a71"),
                ("src/dana_whitfield2.py", "src/[REDACTED:name]2.py"),
                ("[REDACTED:Zorblax]", "[[REDACTED:name]:[REDACTED:name]]"),
                ("Vanderberg Li left", "[REDACTED:name] left"),
                ("id 3f2ed91a-4ed9-4ed1-8ed2-0123456789ed", "id 3f2ed91a-4ed9-4ed1-8ed2-0123456789ed")):
            with self.subTest(text=text):
                self.assertEqual(Scrubber()(text), want)

    def test_any_mix_scrubs_to_itself(self):
        import random
        rnd = random.Random(3)
        bits = ["303-555-0142", "(303) 555-0142", "+1", "+44 20 7946 0958", "Dana", "Whitfield", "Dana Whitfield", "ANA", "zorblax", "name",
                "phone:", "3035550142", "token=", "password: ", "\u2026", " ", "-", ".", "_", "(", ")", "\n", "x", "1", "@example.com",
                "/Users/ana/", "[REDACTED:phone]", "1700000000", '"', "call "]
        for _ in range(4000):
            text = "".join(rnd.choice(bits) for _ in range(rnd.randint(2, 9)))
            once, again = Scrubber()(text), Scrubber()
            self.assertEqual((again(once), again.count), (once, 0), repr(text))

    def test_longer_words_stay(self):
        for text in ("banana Analysis Zorblaxian", "Dana went to Whitfield Street", "the username field"):
            self.assertEqual(Scrubber()(text), text)

    def test_other_redactions_are_kept_whole_and_output_scrubs_to_itself(self):
        text = "Ana dana.whitfield@example.com, 303-555-0142, token=Zx9_Zorblax_1234, name Zorblax /Users/zorblax/x"
        once = Scrubber()(text)
        self.assertEqual(once, "[REDACTED:name] [REDACTED:email], [REDACTED:phone], token=[REDACTED:secret], [REDACTED:name] [REDACTED:name] ~/x")
        again = Scrubber()
        self.assertEqual((again(once), again.count), (once, 0))

    def test_fixed_values_of_the_checkpoint_are_not_names(self):
        protect(["codex", "ok", "abc1234"])
        doc = {"source_harness": "codex", "head_sha": "abc1234", "pressure": {"level": "ok"}, "branch": "codex/fix"}
        self.assertEqual(Scrubber().walk(doc), dict(doc, branch="[REDACTED:name]/fix"))

    def test_no_names_means_no_change(self):
        protect(())
        self.assertEqual(Scrubber()("Dana Whitfield"), "Dana Whitfield")

    def test_hostile_text_stays_fast(self):
        import time
        for text in ("phone" + " " * 100000, "Ana " * 50000, "Ana [REDACTED:name] " * 10000, "Dana Whitfield a@b.co " * 20000, "Dana" + " " * 200000, "303-" * 50000,
                     "+44 " * 50000, "1" * 200000, "-" * 200000):
            start = time.perf_counter()
            Scrubber()(text)
            with self.subTest(text=text[:12]):
                self.assertLess(time.perf_counter() - start, 15)   # runaway patterns took 20 s and more; a slow CI runner takes 5

    def test_ten_thousand_names_stay_fast(self):
        import time
        protect("Person%d Surname%d" % (i, i) for i in range(names.MAX_NAMES))
        text = "person at the port " * 100 + "Person9999 Surname9999"
        start = time.perf_counter()
        self.assertTrue(Scrubber()(text).endswith("[REDACTED:name]"))
        self.assertLess(time.perf_counter() - start, 2.0)


class Phones(unittest.TestCase):
    def test_neighbours_do_not_hide_a_number(self):
        for text in ("303 555 0142 303 555 0143", "303 555 0142 303-555-0143", "303 555 0142\n303 555 0143", "ring +44 20 7946 0958 2026-12-22",
                     "+442079460958 2026-12-22", "Dana+44 20 7946 0958", "Call 303 555 0142 10am-5pm", "phone: 303 5550142", "a\\n303.555.0142"):
            with self.subTest(text=text):
                out = Scrubber()(text)
                self.assertNotRegex(out, r"014[23]|0958")
                self.assertEqual(Scrubber()(out), out)


class CutsBeforeScrubbing(unittest.TestCase):
    """Adapters shorten text first. A cut must not leave half a phone number or half a name in it."""

    def test_no_cut_leaves_a_piece(self):
        self.addCleanup(protect, ())
        protect(["Dana Whitfield"])
        for secret, pieces in (("Dana Whitfield", ("Dana", "Whit")), ("(303) 555-0142", ("303", "555")), ("+1 303 555 0142", ("+1", "303"))):
            text = "please ring " + secret + " about the refund that went out twice last week"
            for limit in range(14, 60):
                out = Scrubber()(fold(text, limit))
                with self.subTest(secret=secret, limit=limit):
                    self.assertFalse([p for p in pieces if p in out], out)
                    self.assertLessEqual(len(fold(text, limit)), limit)


class NamesFile(unittest.TestCase):
    def load(self, text, name="names.txt"):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, name)
            with open(path, "wb") as f:
                f.write(text if isinstance(text, bytes) else text.encode("utf-8"))
            return names.load(path)

    def test_both_formats(self):
        self.assertEqual(self.load("\ufeff# people\r\nDana Whitfield\r\n\r\n  Ana  \n"), ["Dana Whitfield", "Ana"])
        doc = json.dumps({"_comment": "x", "terms": ["Dana Whitfield"], "text_terms": ["Ana"]})
        self.assertEqual(self.load(doc, "names.json"), ["Dana Whitfield", "Ana"])
        self.assertEqual(self.load(doc), ["Dana Whitfield", "Ana"])
        self.assertEqual(self.load("Dana\u200b Whitfield\n\u200b\n"), ["Dana Whitfield"])

    def test_a_list_that_cannot_be_used_is_refused_without_quoting_it(self):
        for text, name in (("", "n.txt"), ("# only a comment\n", "n.txt"), ('{"terms": []}', "n.json"), ('{"terms": ["Dana"', "n.json"),
                           ('["Dana"]', "n.json"), ('{"terms": "Dana"}', "n.json"), ('{"terms": ["Dana", 3]}', "n.json"),
                           ('{"terms": ["Dana"], "comms_builtin_regex": ["Da.a"]}', "n.json"), ('["Dana"]', "n.txt"),
                           ('{"terms": ["Ana"], "names": ["Dana"]}', "n.json"), (b"Dana\xff\xfe", "n.txt"),
                           ("Dana\n" * (names.MAX_NAMES + 1), "n.txt"), ("D" * (names.MAX_BYTES + 1), "n.txt")):
            with self.subTest(text=text[:40]), self.assertRaises(names.NamesError) as caught:
                self.load(text, name)
            self.assertNotIn("Dana", str(caught.exception))


class ProseSecrets(unittest.TestCase):
    """Notes keep inline code and quotes, so a password an agent wrote there must go."""

    def test_quoted_and_command_passwords(self):
        for text, secret in (('I tried the password "Tr0ub4dor&3" but it failed', "Tr0ub4dor"),
                             ("I tried `redis-cli -h db -a S3cretPw99 ping`", "S3cretPw99"),
                             ("I tried `sshpass -p S3cretPw99 ssh box`", "S3cretPw99")):
            with self.subTest(text=text):
                out = Scrubber()(text)
                self.assertNotIn(secret, out)
                self.assertEqual(Scrubber()(out), out)

    def test_long_near_misses_stay_fast(self):
        for text in ("A_" * 60000, "a" * 120000 + "key", "master" * 20000, "prod:" + "a-" * 60000, "a-" * 60000, "x_key " * 20000, "EAAA" * 30000, "abc8Q~" * 20000,
                     '"password": "' * 10000, "API_KEY " * 15000):
            with self.subTest(text=text[:12]):
                start = time.perf_counter()
                Scrubber()(text)
                self.assertLess(time.perf_counter() - start, 15)

    def test_a_run_of_separators_after_a_token_label_stays_fast(self):
        start = time.perf_counter()
        for sep in "_-/":
            Scrubber()("auth token a1" + sep * 26 + "=")   # doubles with each separator when the check can split a run in many ways
        self.assertLess(time.perf_counter() - start, 8)

    def test_plain_words_and_names_stay(self):
        for text in ('the password "field" is empty', "the token `refresh_token` expires", "a secret 'sauce'"):
            self.assertEqual(Scrubber()(text), text)


if __name__ == "__main__":
    unittest.main()
