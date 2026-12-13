"""수집 대상·필터·경로 설정.

환경변수로 덮어쓸 수 있는 값은 os.environ 에서 읽습니다.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
TRADES_DIR = DATA_DIR / "trades"
CHANGES_DIR = DATA_DIR / "changes"
COMPLEXES_FILE = DATA_DIR / "complexes.json"
COMPLEXES_SKIPPED_FILE = DATA_DIR / "complexes_skipped.json"
SUMMARY_FILE = DATA_DIR / "summary.json"
STATE_FILE = DATA_DIR / "state.json"
UNMATCHED_FILE = DATA_DIR / "unmatched.json"
LATEST_CHANGES_FILE = CHANGES_DIR / "latest.json"
WATCHLIST_FILE = ROOT / "watchlist.json"
OVERRIDES_FILE = ROOT / "collector" / "overrides.json"


@dataclass(frozen=True)
class Region:
    """시군구 단위 수집 대상. 필터가 모두 비어 있으면 구 전체."""

    code: str  # 법정동코드 앞 5자리 (LAWD_CD / sigunguCode)
    name: str
    # 법정동명 접두어 목록. 예: ("염창동",) 또는 ("양평동",) → 양평동1가~6가 포함
    umd_filter: tuple[str, ...] = field(default_factory=tuple)
    sido: str = "서울"  # 주소 검색에 붙이는 시·도 이름
    # 행정동명 접두어 목록. 실거래·K-apt 자료는 법정동만 알려 주므로, 행정동으로 범위를 정하려면
    # 단지 좌표가 속한 행정동을 카카오 API 로 조회해 가려낸다. 예: ("아라",) → 아라동, 아라1동, 아라2동
    hdong_filter: tuple[str, ...] = field(default_factory=tuple)
    # 구 이름이 바뀐 지역에서, 주소 검색 결과에 옛 이름이 나와도 인정하기 위한 이름들
    aliases: tuple[str, ...] = field(default_factory=tuple)
    # 새 코드로 K-apt 단지 목록이 비어 있을 때만 대신 조회할 옛 코드
    legacy_codes: tuple[str, ...] = field(default_factory=tuple)

    def accepts_umd(self, umd_name: str) -> bool:
        if not self.umd_filter:
            return True
        name = (umd_name or "").strip()
        return any(name.startswith(prefix) for prefix in self.umd_filter)

    def accepts_hdong(self, hdong_name: str) -> bool:
        if not self.hdong_filter:
            return True
        name = (hdong_name or "").strip()
        return any(name.startswith(prefix) for prefix in self.hdong_filter)

    @property
    def names(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)


REGIONS: tuple[Region, ...] = (
    Region("11440", "마포구"),
    Region("11410", "서대문구"),
    Region("11500", "강서구", ("염창동",)),
    # 양평동(1~6가), 당산역 인근 당산동(1~6가), 문래역 인근 문래동(1~6가)
    Region("11560", "영등포구", ("양평동", "당산동", "문래동")),
    Region("11590", "동작구"),
    # 인천 검단구 아라동(행정동 아라1동·아라2동). 법정동으로는 원당동·당하동의 일부라서,
    # 두 법정동의 단지를 받은 뒤 좌표가 아라동 안에 있는 단지만 남긴다.
    # 검단구는 2026-07-01 서구(28260)에서 분리됐다. 국토부 실거래는 과거 거래도 새 코드(28290)로 준다.
    Region("28290", "검단구", ("원당동", "당하동"), sido="인천", hdong_filter=("아라",),
           aliases=("서구", "서해구"), legacy_codes=("28260",)),
)

REGION_BY_CODE = {r.code: r for r in REGIONS}

# 세대수 기준 (이상)
MIN_HOUSEHOLDS = int(os.environ.get("MIN_HOUSEHOLDS", "300"))

# 제외할 분양형태 (K-apt codeSaleNm: 분양 / 임대 / 혼합). 임대 단지는 매매·전월세 실거래가 없어 지도에서 뺀다.
# 분양과 임대가 섞인 "혼합"은 대부분 일반 단지라 남긴다. 쉼표로 여러 개, 빈 문자열이면 제외 없음.
EXCLUDE_SALE_TYPES = tuple(t.strip() for t in os.environ.get("EXCLUDE_SALE_TYPES", "임대").split(",") if t.strip())

# 제외할 단지 분류 (K-apt codeAptNm: 아파트 / 주상복합 / 연립주택 / 도시형 생활주택(주상복합) 등).
# 분류에 이 글자가 들어 있으면 제외한다. 쉼표로 여러 개, 빈 문자열이면 제외 없음.
EXCLUDE_APT_TYPES = tuple(t.strip() for t in os.environ.get("EXCLUDE_APT_TYPES", "주상복합").split(",") if t.strip())

# 전용면적 범위(㎡). 59타입(59.9x) ~ 84타입(84.9x) 을 포함하도록 여유를 둠.
AREA_MIN = float(os.environ.get("AREA_MIN", "58"))
AREA_MAX = float(os.environ.get("AREA_MAX", "86"))  # 미만

# 평형 묶음: (라벨, 하한 포함, 상한 미만)
TYPE_BUCKETS: tuple[tuple[str, float, float], ...] = (
    ("59", 0.0, 65.0),
    ("70", 65.0, 80.0),
    ("84", 80.0, 1000.0),
)

# 분양형태·단지 분류와 상관없이 항상 남길 단지 (단지코드: 설명). 세대수 기준과 대상 동 기준은 그대로 적용된다.
# K-apt 는 단지 안에 상가 복합동이 있으면 일반 대단지도 "주상복합"으로 분류하는 경우가 있다.
ALWAYS_INCLUDE = {
    "A12013003": "DMC래미안e편한세상 (K-apt 분류는 주상복합)",
    "A10024098": "보라매자이 더 포레스트 (K-apt 분류는 주상복합)",
}

# 최초 수집 시 과거 몇 개월까지 받을지, 매 실행마다 다시 받을 최근 개월 수
BACKFILL_MONTHS = int(os.environ.get("BACKFILL_MONTHS", "24"))
REFRESH_MONTHS = int(os.environ.get("REFRESH_MONTHS", "6"))

# 요약 통계 기준 개월
SUMMARY_WINDOW_MONTHS = 3

# ---- API 주소 (공공데이터포털 명세가 바뀌면 여기만 수정) ----
# K-apt 두 서비스는 2026-08 개편으로 목록 4판, 기본정보 V5 가 되었고 응답이 JSON 이다.
# 버전이 또 오르면 "해당 오픈API 서비스가 없거나 폐기됨" 오류가 난다. 그때 아래 두 주소의 숫자를 올린다.
MOLIT_SALE_URL = os.environ.get(
    "MOLIT_SALE_URL",
    "https://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev",
)
MOLIT_RENT_URL = os.environ.get(
    "MOLIT_RENT_URL",
    "https://apis.data.go.kr/1613000/RTMSDataSvcAptRent/getRTMSDataSvcAptRent",
)
KAPT_LIST_URL = os.environ.get(
    "KAPT_LIST_URL",
    "https://apis.data.go.kr/1613000/AptListService4/getSigunguAptList4",
)
KAPT_BASIS_URL = os.environ.get(
    "KAPT_BASIS_URL",
    "https://apis.data.go.kr/1613000/AptBasisInfoServiceV5/getAphusBassInfoV5",
)
KAKAO_ADDRESS_URL = "https://dapi.kakao.com/v2/local/search/address.json"
KAKAO_KEYWORD_URL = "https://dapi.kakao.com/v2/local/search/keyword.json"
KAKAO_COORD2REGION_URL = "https://dapi.kakao.com/v2/local/geo/coord2regioncode.json"

PAGE_SIZE = 1000
REQUEST_TIMEOUT = 40
REQUEST_RETRIES = 3
REQUEST_SLEEP = 0.2  # 호출 사이 대기(초)
# 단지 기본정보 동시 조회 수. K-apt 서버는 동시 요청에 약해 4개만 보내도 시간 초과가 났다. 1(순차)을 유지한다.
BASIC_WORKERS = int(os.environ.get("BASIC_WORKERS", "1"))


def env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name, default)
    return value if value else default


def clean_service_key(key: str) -> str:
    """공공데이터포털 인증키 정리.

    포털은 같은 키를 Encoding(%2B, %3D 포함)과 Decoding 두 형태로 보여 준다.
    요청 라이브러리가 한 번 인코딩하므로 Decoding 형태로 맞춘다. 앞뒤 공백·줄바꿈도 없앤다.
    """
    from urllib.parse import unquote

    key = (key or "").strip()
    return unquote(key) if "%" in key else key


def type_bucket(area: float) -> str | None:
    for label, lo, hi in TYPE_BUCKETS:
        if lo <= area < hi:
            return label
    return None


def in_area_range(area: float) -> bool:
    return AREA_MIN <= area < AREA_MAX
