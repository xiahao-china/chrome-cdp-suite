# BOSS 直聘只读端点、状态码与常量定义（严禁收录写操作端点）。

from __future__ import annotations

BASE_URL = "https://www.zhipin.com"
HOME_URL = f"{BASE_URL}/"
WEB_GEEK_JOB_URL = f"{BASE_URL}/web/geek/jobs"

SEARCH_PATH = "/wapi/zpgeek/search/joblist.json"
DETAIL_PATH = "/wapi/zpgeek/job/detail.json"
JOB_CARD_PATH = "/wapi/zpgeek/job/card.json"
USER_INFO_PATH = "/wapi/zpuser/wap/getUserInfo.json"

SEARCH_URL = f"{BASE_URL}{SEARCH_PATH}"
DETAIL_URL = f"{BASE_URL}{DETAIL_PATH}"
JOB_CARD_URL = f"{BASE_URL}{JOB_CARD_PATH}"
USER_INFO_URL = f"{BASE_URL}{USER_INFO_PATH}"

ALLOWED_READ_PATHS: frozenset[str] = frozenset(
    {
        SEARCH_PATH,
        DETAIL_PATH,
        JOB_CARD_PATH,
        USER_INFO_PATH,
    }
)

CODE_SUCCESS = 0
CODE_RATE_LIMITED = 9
CODE_IP_RESTRICTED = 31
CODE_ACCOUNT_RESTRICTED = 32
CODE_ACCOUNT_RISK = 36
CODE_STOKEN_EXPIRED = 37

RISK_PLATFORM_CODES: frozenset[int] = frozenset({31, 32, 35, 36, 37, 38})

BOSS_INTERNSHIP_RESPONSE_JOB_TYPE = 4
_MAX_TEXT_INT_BITS = 14284
NATIONWIDE_CITY = "全国"
