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
class Station:
    """역 인근으로 범위를 정할 때 쓰는 역. 좌표는 수집기가 카카오 API 로 조회한다."""

    name: str        # 카카오맵 장소명의 앞부분과 같아야 한다. 예: "발산역" → "발산역 5호선"
    radius_m: int    # 역에서 단지 핀까지 직선거리(m)


@dataclass(frozen=True)
class Region:
    """시군구 단위 수집 대상.

    범위를 정하는 방법은 세 가지이고 함께 쓸 수 있다.
    - umd_filter: 법정동 전체. 이 글자로 시작하는 동의 단지는 모두 포함한다.
    - candidate_umds + hdong_filter: 후보 법정동의 단지 가운데 좌표가 그 행정동 안에 있는 것.
    - candidate_umds + stations: 후보 법정동의 단지 가운데 역에서 반경 안에 있는 것.
    세 가지가 모두 비어 있으면 구 전체다.
    실거래·K-apt 자료는 법정동만 알려 주므로, 행정동이나 역 거리로 범위를 정하려면 먼저 후보 법정동의
    단지를 받고 좌표를 구한 뒤 가려낸다.
    """

    code: str  # 법정동코드 앞 5자리 (LAWD_CD / sigunguCode)
    name: str
    # 법정동명 접두어 목록. 예: ("염창동",) 또는 ("양평동",) → 양평동1가~6가 포함
    umd_filter: tuple[str, ...] = field(default_factory=tuple)
    sido: str = "서울"  # 주소 검색에 붙이는 시·도 이름
    # 행정동이나 역 거리로 가려낼 후보 법정동 (접두어)
    candidate_umds: tuple[str, ...] = field(default_factory=tuple)
    # 행정동명 접두어 목록. 예: ("아라",) → 아라동, 아라1동, 아라2동
    hdong_filter: tuple[str, ...] = field(default_factory=tuple)
    stations: tuple[Station, ...] = field(default_factory=tuple)
    # 구 이름이 바뀐 지역에서, 주소 검색 결과에 옛 이름이 나와도 인정하기 위한 이름들
    aliases: tuple[str, ...] = field(default_factory=tuple)
    # 새 코드로 K-apt 단지 목록이 비어 있을 때만 대신 조회할 옛 코드
    legacy_codes: tuple[str, ...] = field(default_factory=tuple)

    @staticmethod
    def _starts(name: str, prefixes: tuple[str, ...]) -> bool:
        name = (name or "").strip()
        return any(name.startswith(prefix) for prefix in prefixes)

    @property
    def whole_district(self) -> bool:
        return not self.umd_filter and not self.candidate_umds

    def is_whole(self, umd_name: str) -> bool:
        """이 법정동의 단지는 조건 없이 모두 포함하는지."""
        return self.whole_district or self._starts(umd_name, self.umd_filter)

    def is_candidate(self, umd_name: str) -> bool:
        """좌표를 구한 뒤 행정동·역 거리로 가려낼 후보 법정동인지."""
        return self._starts(umd_name, self.candidate_umds)

    def accepts_umd(self, umd_name: str) -> bool:
        """단지 정보를 받아 볼 법정동인지 (전체 포함 동 + 후보 동)."""
        return self.is_whole(umd_name) or self.is_candidate(umd_name)

    def accepts_hdong(self, hdong_name: str) -> bool:
        if not self.hdong_filter:
            return True
        return self._starts(hdong_name, self.hdong_filter)

    def area_check(self, umd_name: str, hdong: str | None, station_dists: dict | None) -> bool | None:
        """단지가 범위 안인지. True/False, 아직 판단할 정보(행정동·역 거리)가 없으면 None."""
        if self.is_whole(umd_name):
            return True
        if not self.is_candidate(umd_name):
            return False
        unknown = False
        if self.hdong_filter:
            if hdong:
                if self._starts(hdong, self.hdong_filter):
                    return True
            else:
                unknown = True
        if self.stations:
            if station_dists is None:
                unknown = True
            elif any(station_dists.get(st.name, float("inf")) <= st.radius_m for st in self.stations):
                return True
        return None if unknown else False

    @property
    def out_of_area_reason(self) -> str:
        return "far" if self.stations and not self.hdong_filter else "hdong"

    @property
    def names(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)


REGIONS: tuple[Region, ...] = (
    Region("11440", "마포구"),
    Region("11410", "서대문구"),
    # 염창동 전체 + 발산역(5호선) 반경 1km. 발산역은 마곡동·내발산동·등촌동 경계에 있어 동 단위로 잡으면
    # 마곡지구와 등촌동 전체가 들어온다. 그래서 주변 법정동의 단지를 받은 뒤 역에서의 거리로 가려낸다.
    Region("11500", "강서구", ("염창동",),
           candidate_umds=("내발산동", "외발산동", "마곡동", "등촌동", "가양동", "화곡동"),
           stations=(Station("발산역", 1000),)),
    # 양평동(1~6가), 당산역 인근 당산동(1~6가), 문래역 인근 문래동(1~6가)
    Region("11560", "영등포구", ("양평동", "당산동", "문래동")),
    Region("11590", "동작구"),
    # 인천 검단구 아라동(행정동 아라1동·아라2동). 법정동으로는 원당동·당하동의 일부라서,
    # 두 법정동의 단지를 받은 뒤 좌표가 아라동 안에 있는 단지만 남긴다.
    # 검단구는 2026-07-01 서구(28260)에서 분리됐다. 국토부 실거래는 과거 거래도 새 코드(28290)로 준다.
    Region("28290", "검단구", sido="인천", candidate_umds=("원당동", "당하동"), hdong_filter=("아라",),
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

# 세대수·분양형태·단지 분류와 상관없이 항상 남길 단지 (단지코드: 설명). 대상 지역(동·역 반경) 기준은 그대로 적용된다.
# K-apt 는 단지 안에 상가 복합동이 있으면 일반 대단지도 "주상복합"으로 분류하는 경우가 있다.
ALWAYS_INCLUDE = {
    "A12013003": "DMC래미안e편한세상 (K-apt 분류는 주상복합)",
    "A10024098": "보라매자이 더 포레스트 (K-apt 분류는 주상복합)",
    "A15704015": "염창롯데캐슬 (등촌역 인근, 284세대로 300세대 미만)",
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
# 서버에 연결 자체가 안 될 때 기다리는 시간(초). 연결이 안 되면 오래 기다려도 소용없어 짧게 둔다.
CONNECT_TIMEOUT = 10
# 카카오 호출이 이만큼 연달아 실패하면 이번 실행에서는 카카오 조회를 멈춘다 (서버 장애 때 실행이 한없이 길어지지 않게).
KAKAO_MAX_CONSECUTIVE_FAILURES = 3
REQUEST_RETRIES = 6  # data.go.kr가 연결을 끊는 일이 잦아 넉넉히 둔다
REQUEST_BACKOFF_MAX = 60  # 재시도 대기 상한(초)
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
