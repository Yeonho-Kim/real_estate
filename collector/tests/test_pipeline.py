import copy
import json

import pytest

from collector import config, diff, summary
from collector.collect_trades import collect, merge_records
from collector.matching import MATCH_VERSION, ComplexIndex, normalize_name
from collector.notify_push import build_messages, filter_events
from collector.store import write_json

from .conftest import COMPLEX, RENT_XML, SALE_XML


def _cx(code, name, umd, jibun, road, approved, households=500):
    return {"kapt_code": code, "name": name, "umd": umd, "jibun": jibun, "households": households,
            "road_address": f"서울특별시 어느구 {road}", "approved": f"{approved}-06-30", "apt_seqs": [], "alt_lots": []}


def test_name_helpers():
    from collector.matching import name_ratio, ordinals_compatible, parse_road, split_name

    assert normalize_name("마포 래미안-푸르지오 아파트(1단지)") == "마포래미안푸르지오"
    assert split_name("마포래미안푸르지오4단지") == ("마포래미안푸르지오", "", "4")
    assert split_name("상도2차 두산위브트레지움 아파트") == ("상도두산위브트레지움", "2", "")
    assert normalize_name("홍제센트럴IPARK") == normalize_name("홍제센트럴아이파크")
    assert name_ratio("영등포중흥에스클래스", "영등포 중흥S-클래스") == 1.0
    assert name_ratio("마포자이더센트리지(102동~112동)", "마포자이 더 센트리지 아파트") == 1.0
    assert parse_road("서울특별시 영등포구 양평동1가 선유서로24길 6") == ("선유서로24길", "6")
    assert parse_road("서울특별시 마포구 마포대로 195") == ("마포대로", "195")
    assert parse_road("") == ("", "")
    # 단지 번호: K-apt 가 단지 전체로 등록한 경우만 허용
    assert ordinals_compatible("마포래미안푸르지오4단지", "마포래미안푸르지오")
    assert not ordinals_compatible("월드컵아이파크", "월드컵아이파크1단지")
    assert not ordinals_compatible("상암월드컵파크2단지", "상암월드컵파크3단지")
    # 차수는 양쪽이 같아야 한다
    assert not ordinals_compatible("북한산두산위브2차", "북한산 두산 위브")
    assert not ordinals_compatible("도화현대", "도화현대1차아파트")
    assert ordinals_compatible("두산위브트레지움2차", "상도2차 두산위브트레지움 아파트")


def test_matching_real_world_cases():
    """첫 실수집에서 확인한 사례. 같은 단지는 붙고, 이름만 비슷한 다른 단지는 붙지 않아야 한다."""
    idx = ComplexIndex([
        _cx("MRP", "마포래미안푸르지오", "아현동", "767", "마포대로 195", 2014, 3885),
        _cx("MJ", "마포자이", "염리동", "521", "독막로42길 2", 2003, 534),
        _cx("MJC", "마포자이 더 센트리지 아파트", "염리동", "45", "숭문길 98", 2018, 927),
        _cx("BDW", "북한산 두산 위브", "홍은동", "467", "홍은중앙로3길 9", 2020, 497),
        _cx("HSF", "힐스테이트  서대문포레스트 아파트", "홍은동", "338-5", "가좌로4길 21", 2023, 623),
        _cx("SLS", "사당롯데캐슬샤인", "사당동", "1132", "사당로27길 190", 2003, 444),
        _cx("DH1", "도화현대1차아파트", "도화동", "357", "새창로 52", 1996, 1021),
        _cx("DCV", "돈의문센트레빌", "냉천동", "261", "독립문로14길 33", 2011, 561),
        _cx("SW1", "신대방우성1차", "신대방동", "565", "여의대방로 22", 1988, 1335),
        _cx("HJ", "흑석자이", "흑석동", "253-89", "서달로 90", 2023, 1772),
        _cx("YJS", "영등포 중흥S-클래스", "양평동1가", "247", "선유서로24길 6", 2021, 308),
    ])
    m = lambda *a, **k: (idx.match(*a, **k) or {}).get("kapt_code")

    # --- 붙어야 하는 경우 ---
    assert m("아현동", "777", "마포래미안푸르지오4단지", "S1", 2014, "마포대로", "195") == "MRP"   # A: 도로명+번호
    assert m("아현동", "777", "마포래미안푸르지오2단지", "S2", 2014, "마포대로", "") == "MRP"      # B: 도로명+이름
    assert m("염리동", "533", "마포자이더센트리지(102동~112동)", "S3", 2022, "숭문길", "") == "MJC"  # B: 건축년도가 달라도 됨
    assert m("양평동1가", "271", "영등포중흥에스클래스", "S4", 2021, "선유서로24길", "") == "YJS"
    assert m("홍은동", "470", "힐스테이트홍은포레스트", "S5", 2023, "가좌로4길", "21") == "HSF"     # A: 이름이 달라도 주소가 같음
    assert m("염리동", "521", "마포자이", "S6", 2003, "독막로42길", "") == "MJ"                    # 지번 일치
    # 매매로 확정된 지번은 도로명이 없는 전월세도 따라간다
    assert m("아현동", "777", "마포래미안푸르지오1단지", "", 2014) == "MRP"
    assert m("홍은동", "470", "힐스테이트홍은포레스트", "", 2023) == "HSF"
    assert idx.by_code["MRP"]["alt_lots"] == ["아현동|777"] and "S1" in idx.by_code["MRP"]["apt_seqs"]

    # --- 붙으면 안 되는 경우 (모두 실제로 잘못 붙었던 사례) ---
    assert m("홍은동", "468", "북한산두산위브2차", "X1", 2021, "홍은중앙로1길", "") is None    # 도로명 다름
    assert m("홍은동", "456", "두산", "X2", 1997, "모래내로", "") is None
    assert m("사당동", "1149", "사당롯데캐슬2차", "X3", 2004, "사당로27길", "") is None        # 도로명 같지만 차수 다름
    assert m("도화동", "547", "도화현대", "X4", 1998, "새창로", "") is None                   # 도로명 같지만 차수·연도 다름
    assert m("냉천동", "260", "동부센트레빌", "X5", 2002, "독립문로14길", "") is None          # 도로명 같지만 이름 다름
    assert m("신대방동", "565-21", "우성2차", "X6", 1995, "여의대방로", "") is None            # 본번만 같음
    assert m("흑석동", "343", "흑석리버파크자이", "X7", 2025, "서달로", "") is None            # 번호 없이는 확신 못 함 → 수동 지정 대상
    assert m("홍은동", "999", "북한산두산위브2차", "", 2021) is None                          # 전월세: 이름·차수 불일치
    assert m("없는동", "1", "마포자이", "X8", 2003, "독막로42길", "2") is None


def test_same_lot_with_several_complexes():
    """한 지번을 여러 단지가 같이 쓰는 경우. 실거래 자료의 줄임 이름으로 골라야 한다."""
    idx = ComplexIndex([
        _cx("GD", "사당극동", "사당동", "105", "사당로 1", 1993),
        _cx("SD4", "사당신동아4단지", "사당동", "105", "사당로 2", 1993),
        _cx("WS43", "사당우성(4-3)아파트", "사당동", "105", "사당로 3", 1993),
        _cx("WS2", "사당우성2단지", "사당동", "105", "사당로 4", 1993),
        _cx("JG1", "대방주공1단지", "대방동", "503", "등용로 1", 1993),
        _cx("JG2", "대방주공2단지", "대방동", "503", "등용로 2", 1993),
    ])
    m = lambda name, umd="사당동", jibun="105": idx.match(umd, jibun, name)["kapt_code"]
    assert m("극동") == "GD" and m("신동아4") == "SD4" and m("사당우성2") == "WS2" and m("우성3") == "WS43"
    assert m("주공2", "대방동", "503") == "JG2" and m("주공1", "대방동", "503") == "JG1"


def test_override_and_learned_seq():
    cx = [_cx("HJ", "흑석자이", "흑석동", "253-89", "서달로 90", 2023, 1772)]
    idx = ComplexIndex(cx, {"11590-5152": "HJ", "_11590-5152": "설명 줄은 무시"})
    assert idx.match("흑석동", "343", "흑석리버파크자이", "11590-5152", 2025, "서달로", "")["kapt_code"] == "HJ"
    assert idx.match("흑석동", "343", "흑석리버파크자이", "", 2025)["kapt_code"] == "HJ"     # 전월세는 지번 별칭으로
    # 저장된 연결은 다음 실행에서도 그대로 쓰인다
    again = ComplexIndex(copy.deepcopy(cx))
    assert again.match("흑석동", "343", "이름이바뀌어도", "11590-5152")["kapt_code"] == "HJ"
    assert again.match("흑석동", "343", "흑석리버파크자이")["kapt_code"] == "HJ"
    # 규칙이 바뀌면 저장된 연결을 버린다
    again.reset_learned()
    assert again.match("흑석동", "343", "흑석리버파크자이", "11590-5152", 2025, "서달로", "") is None
    assert again.by_code["HJ"]["apt_seqs"] == [] and again.by_code["HJ"]["alt_lots"] == []


def test_merge_records_replaces_refreshed_months():
    old = [{"key": "a", "date": "2026-10-01", "floor": 1}, {"key": "b", "date": "2026-08-01", "floor": 1}]
    fresh = [{"key": "c", "date": "2026-10-05", "floor": 2}]
    merged = merge_records(old, fresh, {"202610"})
    assert [r["key"] for r in merged] == ["c", "b"]


def _fake_fetch(monkeypatch):
    from collector import collect_trades, molit_api

    def fake_sales(key, lawd, ym):
        return molit_api.parse_sales(SALE_XML)[0] if lawd == "11440" else []

    def fake_rents(key, lawd, ym):
        return molit_api.parse_rents(RENT_XML)[0] if lawd == "11440" else []

    monkeypatch.setattr(collect_trades, "fetch_sales", fake_sales)
    monkeypatch.setattr(collect_trades, "fetch_rents", fake_rents)


def test_collect_diff_summary_end_to_end(monkeypatch, tmp_data_dir):
    _fake_fetch(monkeypatch)
    write_json(config.COMPLEXES_FILE, {"complexes": [copy.deepcopy(COMPLEX)]})

    # 1차 실행: 전부 신규지만 first_run 이라 알림 없음
    result = collect("KEY", ["202610"])
    assert result["stats"]["sales_filtered"] == 2  # 114㎡ 제외
    assert set(result["sales_by"]) == {"A13376001"}
    trades = json.loads((config.TRADES_DIR / "A13376001.json").read_text())
    assert len(trades["sales"]) == 2 and len(trades["rents"]) == 2
    # aptSeq 학습이 마스터에 저장됨
    master = json.loads(config.COMPLEXES_FILE.read_text())
    assert master["complexes"][0]["apt_seqs"] == ["11440-3214"] and master["match_version"] == MATCH_VERSION
    unmatched = json.loads(config.UNMATCHED_FILE.read_text())
    assert unmatched["items"] == []

    state = diff.load_state()
    events = diff.compute_events(state, result["sales_by"], result["rents_by"], master["complexes"])
    # 해제건은 신규 알림 대상이 아니고, 신규 매매 1 + 전월세 2
    assert sorted(e["type"] for e in events) == ["new_rent", "new_rent", "new_sale"]
    state = diff.update_state(state, result["sales_by"], result["rents_by"])
    assert len(state["sale_keys"]) == 2 and len(state["cancelled_keys"]) == 1

    # 2차 실행: 같은 데이터면 변화 없음
    events2 = diff.compute_events(state, result["sales_by"], result["rents_by"], master["complexes"])
    assert events2 == []

    s = summary.build_summary(master["complexes"], events)
    item = s["complexes"][0]
    assert item["new_events"] == 1 and item["sale_count"] == 1      # 핀의 새 거래 표시는 매매만 센다 (전월세 2건 제외)
    assert item["types"]["84"]["avg"] == 185000 and item["types"]["84"]["jeonse_avg"] == 95000
    assert item["types"]["84"]["jeonse_ratio"] == 51
    assert "59" not in item["types"]  # 해제건과 월세만 있어 통계 제외


def test_filter_events_and_messages():
    sale = {"key": "k1", "area": 84.9, "price": 185000, "floor": 15, "date": "2026-10-12", "dealing": "중개거래", "cancelled": False}
    rent = {"key": "k2", "area": 84.9, "deposit": 10000, "monthly": 250, "floor": 4, "date": "2026-10-21", "contract_type": "갱신"}
    events = [
        {"type": "new_sale", "kapt_code": "A", "name": "단지A", "record": sale},
        {"type": "new_rent", "kapt_code": "A", "name": "단지A", "record": rent},
        {"type": "new_sale", "kapt_code": "B", "name": "단지B", "record": dict(sale, key="k3", price=90000, area=59.9)},
    ]
    # 전체 규칙: 매매만
    out = filter_events(events, {"notify_new_sales": True, "notify_new_rents": False})
    assert [e["record"]["key"] for e in out] == ["k1", "k3"]
    # 가격 상한
    out = filter_events(events, {"notify_new_sales": True, "max_price": 100000})
    assert [e["record"]["key"] for e in out] == ["k3"]
    # 특정 단지 규칙
    out = filter_events(events, {"complexes": [{"kapt_code": "A", "types": ["84"], "rents": True}]})
    assert [e["record"]["key"] for e in out] == ["k1", "k2"]
    msgs = build_messages(out, "https://x.github.io/r/")
    assert msgs[0]["title"] == "단지A 85㎡ 신규 매매" and "18억 5,000만원" in msgs[0]["body"]
    assert msgs[1]["title"] == "단지A 85㎡ 신규 월세" and "월 250만원" in msgs[1]["body"]
    digest = build_messages(events * 3, "https://x/")
    assert len(digest) == 1 and digest[0]["title"].startswith("신규 실거래 9건")


def test_vapid_key_roundtrip():
    from py_vapid import Vapid

    from collector.gen_vapid import generate

    pub, priv = generate()
    v = Vapid.from_string(priv)
    assert v.private_key is not None
    assert len(pub) == 87


def test_build_complexes_end_to_end_with_json_api(monkeypatch, tmp_data_dir):
    """HTTP 만 가짜로 바꿔 단지 마스터 생성 전체를 돌린다 (목록 페이징, 세대수·동 필터, 좌표)."""
    from collector import build_complexes, http

    from .test_parsing import KAPT_BASIC_JSON

    calls = []

    class Resp:
        def __init__(self, text, status=200, payload=None):
            self.text, self.status_code, self._payload = text, status, payload

        def json(self):
            return self._payload

    def listing(rows, total):
        return json.dumps({"response": {"header": {"resultCode": "00"}, "body": {"items": rows, "totalCount": total}}})

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append((url.rsplit("/", 1)[-1], dict(params)))
        if "getSigunguAptList4" in url:
            assert params["serviceKey"] == "KEY"
            if params["sigunguCode"] == "11440":
                # 서버가 한 번에 1건만 주는 경우의 페이징
                rows = [{"kaptCode": "A13376001", "kaptName": "마포래미안푸르지오", "as3": "아현동"},
                        {"kaptCode": "A13300001", "kaptName": "작은단지", "as3": "공덕동"}]
                page = params["pageNo"]
                return Resp(listing(rows[page - 1:page], 2))
            if params["sigunguCode"] == "11500":
                return Resp(listing([{"kaptCode": "G1", "kaptName": "방화단지", "as3": "방화동"}], 1))
            return Resp(listing([], 0))
        if "getAphusBassInfoV5" in url:
            if params["kaptCode"] == "A13300001":
                small = json.loads(KAPT_BASIC_JSON)
                small["response"]["body"]["item"].update(kaptCode="A13300001", kaptName="작은단지", kaptdaCnt=120)
                return Resp(json.dumps(small))
            return Resp(KAPT_BASIC_JSON)
        if "address.json" in url:
            assert headers["Authorization"] == "KakaoAK REST"
            assert params["query"] == "서울 마포구 마포대로 195"          # 도로명과 건물번호만 뽑아 보낸다
            return Resp("", payload={"documents": [{"x": "126.9561", "y": "37.5541", "road_address": {
                "region_2depth_name": "마포구", "road_name": "마포대로", "main_building_no": "195", "sub_building_no": "",
                "x": "126.9561", "y": "37.5541"}}]})
        if "keyword.json" in url:
            assert params["x"] == 126.9561 and params["y"] == 37.5541 and params["radius"] == 500
            return Resp("", payload={"documents": [
                {"id": "111", "place_name": "마포래미안푸르지오 관리사무소", "category_name": "부동산 > 주거시설 > 아파트 > 아파트관리사무소",
                 "road_address_name": "서울 마포구 마포대로 195", "distance": "20", "x": "126.9560", "y": "37.5540"},
                {"id": "26338954", "place_name": "마포래미안푸르지오아파트", "category_name": "부동산 > 주거시설 > 아파트",
                 "road_address_name": "서울 마포구 마포대로 195", "distance": "35", "x": "126.9545", "y": "37.5530"},
            ]})
        raise AssertionError(url)

    monkeypatch.setattr(http.requests, "get", fake_get)
    result = build_complexes.build("KEY", "REST")

    assert [c["kapt_code"] for c in result] == ["A13376001"]      # 120세대 단지 제외
    r = result[0]
    assert r["sgg_name"] == "마포구"
    assert r["kakao_place_id"] == "26338954" and r["kakao_place_name"] == "마포래미안푸르지오아파트"
    # 핀은 카카오 장소 좌표, 주소 좌표는 따로 남기고 둘 사이 거리를 기록한다
    assert (r["lat"], r["lng"]) == (37.5530, 126.9545) and r["geo_source"] == "place"
    assert (r["addr_lat"], r["addr_lng"], r["addr_source"]) == (37.5541, 126.9561, "road")
    assert 150 < r["place_dist"] < 200 and r["geo_v"] == 2
    saved = json.loads(config.COMPLEXES_FILE.read_text())
    assert saved["count"] == 1 and saved["skipped"]["households"] == 1 and saved["skipped"]["umd"] == 1
    assert saved["listed"]["마포구"] == 2 and saved["listed"]["강서구"] == 1
    skipped = json.loads(config.COMPLEXES_SKIPPED_FILE.read_text())["items"]
    assert {(i["name"], i["reason"], i["households"]) for i in skipped} == {("작은단지", "households", 120), ("방화단지", "umd", None)}
    # 대상이 아닌 동(방화동)의 단지는 기본정보를 부르지 않고 목록 단계에서 걸러진다
    assert not any(name == "getAphusBassInfoV5" and p.get("kaptCode") == "G1" for name, p in calls)
    assert sum(1 for name, p in calls if name == "getSigunguAptList4" and p["sigunguCode"] == "11440") == 2
    # 한 번 찾은 단지는 다시 찾지 않는다
    before = sum(1 for name, _ in calls if name == "keyword.json")
    build_complexes.build("KEY", "REST")
    assert sum(1 for name, _ in calls if name == "keyword.json") == before


def test_households_falls_back_to_ho_count():
    from collector.kapt_api import parse_basic

    def body(**fields):
        return json.dumps({"response": {"header": {"resultCode": "00"}, "body": {"item": dict(
            kaptCode="A1", kaptName="새단지", kaptAddr="서울특별시 동작구 흑석동 343 새단지", **fields)}}})

    assert parse_basic(body(kaptdaCnt=None, hoCnt=1772)).households == 1772       # 세대수 비어 있음
    assert parse_basic(body(kaptdaCnt="0", hoCnt="959")).households == 959        # 세대수 0
    assert parse_basic(body(kaptdaCnt=500, hoCnt=520)).households == 500          # 있으면 세대수 우선
    assert parse_basic(body()).households == 0


def test_state_reset_when_complex_set_changes(tmp_data_dir):
    from collector.main import reset_state_if_complexes_changed

    write_json(config.STATE_FILE, {"sale_keys": ["a"]})
    assert reset_state_if_complexes_changed({"A", "B"}, {"A", "B"}) is False and config.STATE_FILE.exists()
    assert reset_state_if_complexes_changed({"A", "B"}, {"A"}) is False and config.STATE_FILE.exists()   # 빠지기만 함
    assert reset_state_if_complexes_changed({"A", "B"}, {"A", "B", "C"}) is True and not config.STATE_FILE.exists()
    assert reset_state_if_complexes_changed({"A"}, {"B"}) is False   # 이미 없음


def test_build_reuses_known_complexes_and_stops_on_quota(monkeypatch, tmp_data_dir):
    """아는 단지는 다시 조회하지 않고, 한도 초과 시 받은 데까지만 저장한다."""
    from collector import build_complexes, kapt_api
    from collector.http import ApiError, QuotaExceeded
    from collector.kapt_api import parse_basic

    from .test_parsing import KAPT_BASIC_JSON

    monkeypatch.setattr(config, "REGIONS", (config.Region("11440", "마포구"),))
    write_json(config.COMPLEXES_FILE, {"complexes": [copy.deepcopy(COMPLEX)]})          # 이미 마스터에 있음
    write_json(config.COMPLEXES_SKIPPED_FILE, {"items": [
        {"kapt_code": "SMALL", "name": "작은단지", "sgg_name": "마포구", "umd": "공덕동", "households": 120, "ho_count": None, "address": "", "reason": "households"},
        {"kapt_code": "LATER", "name": "어제못받음", "sgg_name": "마포구", "umd": "공덕동", "households": None, "ho_count": None, "address": "", "reason": "not_fetched"},
    ]})
    listing = [{"kapt_code": c, "name": c, "as3": "공덕동"} for c in ("A13376001", "SMALL", "LATER", "NEW1", "NEW2", "NEW3")]
    monkeypatch.setattr(build_complexes, "fetch_list", lambda key, code: listing)
    asked = []

    def fake_basic(key, code):
        asked.append(code)
        if code == "NEW2":
            raise QuotaExceeded("portal error 22: LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR")
        data = json.loads(KAPT_BASIC_JSON)
        data["response"]["body"]["item"].update(kaptCode=code, kaptName=code, kaptdaCnt=800)
        return parse_basic(json.dumps(data))

    monkeypatch.setattr(build_complexes, "fetch_basic", fake_basic)
    result = build_complexes.build("KEY", None)

    assert asked == ["LATER", "NEW1", "NEW2"]                    # 아는 단지는 조회 안 함, 한도 뒤로는 중단
    assert sorted(c["kapt_code"] for c in result) == ["A13376001", "LATER", "NEW1"]
    assert next(c for c in result if c["kapt_code"] == "A13376001")["lat"] == 37.55   # 기존 좌표 유지
    skipped = {i["kapt_code"]: i["reason"] for i in json.loads(config.COMPLEXES_SKIPPED_FILE.read_text())["items"]}
    assert skipped == {"SMALL": "households", "NEW2": "not_fetched", "NEW3": "not_fetched"}
    assert json.loads(config.COMPLEXES_FILE.read_text())["skipped"]["not_fetched"] == 2

    # 일시 오류는 다시 시도해서 성공한다
    monkeypatch.setattr(kapt_api.time, "sleep", lambda s: None)
    attempts = []

    class Resp:
        status_code = 200

        def __init__(self, text):
            self.text = text

    def flaky_get(url, params, headers=None):
        attempts.append(1)
        if len(attempts) < 3:
            return Resp('{"OpenAPI_ServiceResponse":{"cmmMsgHeader":{"returnAuthMsg":"HTTP ROUTING ERROR","returnReasonCode":"04"}}}')
        return Resp(KAPT_BASIC_JSON)

    monkeypatch.setattr(kapt_api, "get", flaky_get)
    assert kapt_api.fetch_basic("KEY", "A13376001").households == 3885 and len(attempts) == 3
    attempts.clear()
    monkeypatch.setattr(kapt_api, "get", lambda url, params, headers=None: Resp('{"OpenAPI_ServiceResponse":{"cmmMsgHeader":{"returnAuthMsg":"HTTP ROUTING ERROR","returnReasonCode":"04"}}}'))
    with pytest.raises(ApiError, match="HTTP ROUTING ERROR"):
        kapt_api.fetch_basic("KEY", "A13376001")


def test_rematch_when_rules_change(monkeypatch, tmp_data_dir):
    """연결 규칙 버전이 다르면 저장된 연결을 버리고, 알림 없이 전체 기간을 다시 받는다."""
    from collector import collect_trades, main

    _fake_fetch(monkeypatch)
    stale = copy.deepcopy(COMPLEX)
    stale["apt_seqs"] = ["WRONG-1"]
    write_json(config.COMPLEXES_FILE, {"match_version": 1, "complexes": [stale]})
    write_json(config.STATE_FILE, {"sale_keys": ["old"], "rent_keys": [], "cancelled_keys": []})
    write_json(config.TRADES_DIR / "A13376001.json", {"sales": [{"key": "bad", "date": "2025-12-01", "floor": 1}], "rents": []})
    assert collect_trades.needs_rematch()
    asked = []
    real = collect_trades.fetch_sales
    monkeypatch.setattr(collect_trades, "fetch_sales", lambda k, lawd, ym: (asked.append(ym), real(k, lawd, ym))[1])
    monkeypatch.setenv("DATA_GO_KR_KEY", "KEY")
    main.main(["collect"])

    assert len(set(asked)) == config.BACKFILL_MONTHS                       # 전체 기간
    master = json.loads(config.COMPLEXES_FILE.read_text())
    assert master["match_version"] == MATCH_VERSION and master["complexes"][0]["apt_seqs"] == ["11440-3214"]
    trades = json.loads((config.TRADES_DIR / "A13376001.json").read_text())
    assert "bad" not in {r["key"] for r in trades["sales"]}                # 예전 연결 결과는 사라짐
    changes = json.loads(config.LATEST_CHANGES_FILE.read_text())
    assert changes["first_run"] is True and changes["count"] == 0          # 알림 없음
    assert not collect_trades.needs_rematch()


def test_unmatched_report_has_override_hints(monkeypatch, tmp_data_dir):
    """연결 못 한 거래에는 수동 지정에 필요한 aptSeq·도로명이 함께 남는다."""
    _fake_fetch(monkeypatch)
    other = copy.deepcopy(COMPLEX)
    other.update(kapt_code="ELSE", name="전혀다른단지", jibun="1", road_address="서울특별시 마포구 다른길 9")
    write_json(config.COMPLEXES_FILE, {"match_version": MATCH_VERSION, "complexes": [other]})
    collect("KEY", ["202610"])
    items = json.loads(config.UNMATCHED_FILE.read_text())["items"]
    assert len(items) == 1
    assert items[0] == {"where": "마포구|아현동|777|마포래미안푸르지오", "count": 4, "sales": 2, "rents": 2,
                        "apt_seq": "11440-3214", "road": "마포대로 195", "build_year": 2014}


def test_rental_complexes_are_excluded(monkeypatch, tmp_data_dir):
    """임대 단지는 마스터에서 빠진다. 이미 마스터에 있던 임대 단지도 빠지고 거래 파일이 지워진다."""
    from collector import build_complexes
    from collector.kapt_api import parse_basic

    from .test_parsing import KAPT_BASIC_JSON

    monkeypatch.setattr(config, "REGIONS", (config.Region("11440", "마포구"),))
    old_rental = dict(copy.deepcopy(COMPLEX), kapt_code="RENT_OLD", name="예전임대", sale_type="임대")
    write_json(config.COMPLEXES_FILE, {"complexes": [copy.deepcopy(COMPLEX), old_rental]})
    write_json(config.TRADES_DIR / "RENT_OLD.json", {"sales": [], "rents": []})
    write_json(config.TRADES_DIR / "A13376001.json", {"sales": [], "rents": []})
    write_json(config.COMPLEXES_SKIPPED_FILE, {"items": [
        {"kapt_code": "RENT_KNOWN", "name": "확인된임대", "sgg_name": "마포구", "umd": "공덕동", "households": 800,
         "ho_count": 800, "sale_type": "임대", "address": "", "reason": "rental"},
    ]})
    listing = [{"kapt_code": c, "name": c, "as3": "공덕동"} for c in ("A13376001", "RENT_OLD", "RENT_KNOWN", "RENT_NEW", "MIXED")]
    monkeypatch.setattr(build_complexes, "fetch_list", lambda key, code: listing)
    asked = []

    def fake_basic(key, code):
        asked.append(code)
        data = json.loads(KAPT_BASIC_JSON)
        data["response"]["body"]["item"].update(kaptCode=code, kaptName=code, kaptdaCnt=900,
                                                codeSaleNm="임대" if code == "RENT_NEW" else "혼합")
        return parse_basic(json.dumps(data))

    monkeypatch.setattr(build_complexes, "fetch_basic", fake_basic)
    result = build_complexes.build("KEY", None)

    assert sorted(c["kapt_code"] for c in result) == ["A13376001", "MIXED"]       # 분양·혼합만 남음
    assert asked == ["RENT_NEW", "MIXED"]                                         # 이미 아는 임대 단지는 조회 안 함
    skipped = {i["kapt_code"]: i["reason"] for i in json.loads(config.COMPLEXES_SKIPPED_FILE.read_text())["items"]}
    assert skipped == {"RENT_OLD": "rental", "RENT_KNOWN": "rental", "RENT_NEW": "rental"}
    assert not (config.TRADES_DIR / "RENT_OLD.json").exists() and (config.TRADES_DIR / "A13376001.json").exists()

    # 제외 규칙을 끄면 다시 들어온다 (기준이 바뀌면 캐시가 아니라 지금 기준으로 판단)
    monkeypatch.setattr(config, "EXCLUDE_SALE_TYPES", ())
    result = build_complexes.build("KEY", None)
    assert {"RENT_OLD", "RENT_KNOWN", "RENT_NEW"} <= {c["kapt_code"] for c in result}


def test_search_name_and_address():
    from collector.summary import search_name, short_address

    assert search_name("흑석자이", ["흑석리버파크자이"] * 3) == "흑석리버파크자이"            # 실거래 이름이 더 구체적
    assert search_name("노량진우성", ["우성"]) == "노량진우성"                                # 실거래 이름이 너무 짧음
    assert search_name("사당 대림아파트", ["대림(169-8)"]) == "사당 대림"
    assert search_name("마포래미안푸르지오", ["마포래미안푸르지오4단지", "마포래미안푸르지오1단지"]) == "마포래미안푸르지오"
    assert search_name("DMC파크뷰자이아파트", ["DMC파크뷰자이1단지", "DMC파크뷰자이2단지", "DMC파크뷰자이1단지(임대)"]) == "DMC파크뷰자이"
    assert search_name("상암월드컵파크2단지", ["상암월드컵파크2단지"]) == "상암월드컵파크2단지"
    assert search_name("힐스테이트  서대문포레스트 아파트", []) == "힐스테이트 서대문포레스트"
    assert search_name("도화현대1차아파트", ["도화동현대", "도화현대"]) == "도화현대1차"
    assert short_address("서울특별시 마포구 마포대로 195") == "마포구 마포대로 195"
    assert short_address("") == ""


def test_rebuild_keeps_match_version_and_state(monkeypatch, tmp_data_dir):
    """단지 마스터를 다시 만들어도 연결 규칙 버전이 남아야 한다.

    지워지면 다음 수집이 전체 기간을 다시 받고 변화 감지 기준을 초기화한다 (실제로 한 번 일어난 문제).
    """
    from collector import build_complexes, collect_trades, main

    monkeypatch.setattr(config, "REGIONS", (config.Region("11440", "마포구"),))
    rental = dict(copy.deepcopy(COMPLEX), kapt_code="RENT", name="임대단지", sale_type="임대")
    write_json(config.COMPLEXES_FILE, {"match_version": MATCH_VERSION, "complexes": [copy.deepcopy(COMPLEX), rental]})
    write_json(config.STATE_FILE, {"sale_keys": ["k"], "rent_keys": [], "cancelled_keys": []})
    monkeypatch.setattr(build_complexes, "fetch_list", lambda key, code: [
        {"kapt_code": "A13376001", "name": "x", "as3": "아현동"}, {"kapt_code": "RENT", "name": "y", "as3": "아현동"}])
    monkeypatch.setenv("DATA_GO_KR_KEY", "KEY")
    main.main(["complexes", "--no-geocode"])

    master = json.loads(config.COMPLEXES_FILE.read_text())
    assert [c["kapt_code"] for c in master["complexes"]] == ["A13376001"]
    assert master["match_version"] == MATCH_VERSION
    assert not collect_trades.needs_rematch()
    assert config.STATE_FILE.exists()          # 단지가 빠지기만 했으므로 기준 상태 유지


def test_pick_kakao_place():
    """카카오 검색 결과에서 단지에 해당하는 장소만 고른다."""
    from collector.geocode import is_apartment_place, pick_place

    apt = {"id": "1", "place_name": "마포쌍용황금아파트", "category_name": "부동산 > 주거시설 > 아파트",
           "road_address_name": "서울 마포구 마포대로4라길 30", "distance": "40"}
    office = dict(apt, id="2", place_name="마포쌍용황금아파트 관리사무소", category_name="부동산 > 주거시설 > 아파트 > 아파트관리사무소")
    shop = dict(apt, id="3", place_name="마포쌍용황금아파트상가", category_name="부동산 > 상가,빌딩")
    neighbor = {"id": "4", "place_name": "마포한화오벨리스크아파트", "category_name": "부동산 > 주거시설 > 아파트",
                "road_address_name": "서울 마포구 마포대로 33", "distance": "120"}
    assert is_apartment_place(apt) and not is_apartment_place(office) and not is_apartment_place(shop)

    road = "서울특별시 마포구 마포대로4라길 30"
    assert pick_place([office, shop, neighbor, apt], "마포쌍용황금", road)["id"] == "1"
    # 이름이 전혀 달라도 도로명 주소가 같으면 같은 단지 (K-apt 흑석자이 = 카카오 흑석리버파크자이)
    renamed = {"id": "9", "place_name": "흑석리버파크자이아파트", "category_name": "부동산 > 주거시설 > 아파트",
               "road_address_name": "서울 동작구 서달로 90", "distance": "210"}
    assert pick_place([renamed], "흑석자이", "서울특별시 동작구 서달로 90")["id"] == "9"
    # 주소가 달라도 가깝고 이름이 비슷하면 인정
    moved = dict(apt, id="5", road_address_name="서울 마포구 마포대로4라길 28", distance="60")
    assert pick_place([moved], "마포쌍용황금", road)["id"] == "5"
    # 이웃 단지, 멀리 있는 같은 이름, 아파트가 아닌 곳은 고르지 않는다
    assert pick_place([neighbor], "마포쌍용황금", road) is None
    assert pick_place([dict(moved, distance="400")], "마포쌍용황금", road) is None
    assert pick_place([office, shop], "마포쌍용황금", road) is None
    assert pick_place([], "마포쌍용황금", road) is None


def test_split_road_handles_dong_inside_address():
    """K-apt 도로명 주소에 동 이름이 끼어 있어도 도로명과 건물번호를 뽑는다.

    예전 코드는 '양평동1가' 의 숫자를 건물번호로 착각해 뒤를 잘라 냈고,
    양평동 9개 단지의 핀이 동 중심점에 겹쳐 찍혔다.
    """
    from collector.geocode import split_road

    assert split_road("서울특별시 영등포구 양평동1가 선유서로24길 6") == ("선유서로24길", "6")
    assert split_road("서울특별시 영등포구 양평동3가 선유로 207") == ("선유로", "207")
    assert split_road("서울특별시 서대문구 충정로3가 경기대로 26-26") == ("경기대로", "26-26")
    assert split_road("서울특별시 마포구 마포대로4라길 30") == ("마포대로4라길", "30")
    assert split_road("서울특별시 동작구 장승배기로11가길 11") == ("장승배기로11가길", "11")
    assert split_road("서울특별시 마포구 아현동 777 마포래미안푸르지오") == ("", "")
    assert split_road("") == ("", "")


def test_geocode_accepts_only_matching_address(monkeypatch):
    """카카오가 돌려준 주소의 구·도로명·건물번호가 같을 때만 좌표로 인정한다."""
    from collector import geocode

    def road_doc(gu, road, main, sub, x, y):
        return {"x": "0", "y": "0", "road_address": {"region_2depth_name": gu, "road_name": road,
                "main_building_no": main, "sub_building_no": sub, "x": str(x), "y": str(y)}}

    def lot_doc(gu, dong, main, sub, x, y):
        return {"x": str(x), "y": str(y), "address": {"region_2depth_name": gu, "region_3depth_name": dong,
                "main_address_no": main, "sub_address_no": sub, "x": str(x), "y": str(y)}}

    queries = []
    answers = {}

    def fake_search(rest_key, url, params):
        queries.append(params["query"])
        return answers.get(params["query"], [])

    monkeypatch.setattr(geocode, "_search", fake_search)
    rec = {"name": "영등포 중흥S-클래스", "sgg_name": "영등포구", "umd": "양평동1가", "jibun": "247",
           "road_address": "서울특별시 영등포구 양평동1가 선유서로24길 6"}

    # 1) 도로명: 다른 번호·다른 구의 결과는 건너뛰고 맞는 것을 고른다
    answers["서울 영등포구 선유서로24길 6"] = [
        road_doc("영등포구", "선유서로24길", "16", "", 1, 1),
        road_doc("강서구", "선유서로24길", "6", "", 2, 2),
        road_doc("영등포구", "선유서로24길", "6", "", 126.8885, 37.5262),
    ]
    assert geocode.geocode_complex("K", rec) == (37.5262, 126.8885, "road")
    assert queries == ["서울 영등포구 선유서로24길 6"]      # '양평동1가' 에서 자르지 않는다

    # 2) 도로명 결과가 맞지 않으면 지번으로
    answers["서울 영등포구 선유서로24길 6"] = [road_doc("영등포구", "선유서로24길", "16", "", 1, 1)]
    answers["서울 영등포구 양평동1가 247"] = [lot_doc("영등포구", "양평동2가", "247", "", 9, 9),
                                         lot_doc("영등포구", "양평동1가", "247", "", 126.8880, 37.5260)]
    assert geocode.geocode_complex("K", rec) == (37.5260, 126.8880, "lot")

    # 3) 건물 부번이 있는 주소
    rec2 = dict(rec, road_address="서울특별시 서대문구 충정로3가 경기대로 26-26", sgg_name="서대문구")
    answers["서울 서대문구 경기대로 26-26"] = [road_doc("서대문구", "경기대로", "26", "26", 126.96, 37.56)]
    assert geocode.geocode_complex("K", rec2) == (37.56, 126.96, "road")

    # 4) 아무것도 맞지 않으면 None (엉뚱한 좌표를 쓰지 않는다)
    answers.clear()
    assert geocode.geocode_complex("K", rec) is None
    assert 105 < geocode.distance_m(37.5262, 126.8885, 37.5262, 126.8897) < 107


def test_locate_and_regeocode_on_version_change(monkeypatch, tmp_data_dir):
    """핀 좌표 선택, 그리고 좌표 구하는 방식이 바뀌면 예전 좌표를 전부 다시 구하는지."""
    from collector import build_complexes

    place = {"id": "77", "name": "양평동6차현대아파트", "lat": 37.5301, "lng": 126.8921, "same_road": True}
    monkeypatch.setattr(build_complexes, "geocode_complex", lambda key, rec: (37.5298, 126.8925, "road"))
    monkeypatch.setattr(build_complexes, "find_kakao_place", lambda key, name, road, lat, lng: place if name != "장소없음" else None)

    rec = {"name": "양평동6차현대아파트", "road_address": "서울특별시 영등포구 양평동3가 선유로 207", "lat": 37.529368, "lng": 126.891016}
    build_complexes.locate("K", rec)
    assert (rec["lat"], rec["lng"], rec["geo_source"]) == (37.5301, 126.8921, "place")
    assert rec["kakao_place_id"] == "77" and 40 < rec["place_dist"] < 60 and rec["geo_v"] == 2

    none = {"name": "장소없음", "road_address": "서울특별시 영등포구 선유로 1"}
    build_complexes.locate("K", none)
    assert (none["lat"], none["lng"], none["geo_source"]) == (37.5298, 126.8925, "road")
    assert none["kakao_place_id"] == "" and none["place_dist"] is None

    # 주소 좌표를 전혀 못 구하면 예전 좌표를 지우지 않고, 다음에 다시 시도하도록 버전을 적지 않는다
    monkeypatch.setattr(build_complexes, "geocode_complex", lambda key, rec: None)
    failed = {"name": "x", "road_address": "", "lat": 1.0, "lng": 2.0}
    build_complexes.locate("K", failed)
    assert (failed["lat"], failed["lng"]) == (1.0, 2.0) and "geo_v" not in failed and failed["geo_source"] == "none"

    # 예전 방식으로 구한 좌표(geo_v 없음)는 다음 재생성에서 다시 구한다
    monkeypatch.setattr(config, "REGIONS", (config.Region("11440", "마포구"),))
    monkeypatch.setattr(build_complexes, "geocode_complex", lambda key, rec: (37.55, 126.95, "road"))
    old = copy.deepcopy(COMPLEX)                       # lat 37.55, lng 126.95, geo_v 없음
    old["lat"], old["lng"] = 37.0, 127.0               # 틀린 좌표
    write_json(config.COMPLEXES_FILE, {"complexes": [old]})
    monkeypatch.setattr(build_complexes, "fetch_list", lambda key, code: [{"kapt_code": "A13376001", "name": "x", "as3": "아현동"}])
    result = build_complexes.build("KEY", "REST")
    assert (result[0]["lat"], result[0]["lng"]) == (37.5301, 126.8921) and result[0]["geo_v"] == 2
    calls = []
    monkeypatch.setattr(build_complexes, "geocode_complex", lambda key, rec: calls.append(1) or (0.0, 0.0, "road"))
    build_complexes.build("KEY", "REST")
    assert calls == []                                 # 이미 새 방식으로 구했으면 다시 구하지 않는다


def test_mixed_use_complexes_are_excluded(monkeypatch, tmp_data_dir):
    """주상복합은 마스터에서 빠진다. 예전에 받아 분류(apt_type)가 없는 단지는 기본정보를 다시 받아 판단한다."""
    from collector import build_complexes
    from collector.build_complexes import exclusion_reason
    from collector.kapt_api import parse_basic

    from .test_parsing import KAPT_BASIC_JSON

    assert exclusion_reason(900, "분양", "주상복합") == "mixed_use"
    assert exclusion_reason(900, "분양", "도시형 생활주택(주상복합)") == "mixed_use"
    assert exclusion_reason(900, "분양", "", "동작상떼빌주상복합") == "mixed_use"      # 분류가 비어도 이름으로
    assert exclusion_reason(900, "분양", "아파트", "마포래미안푸르지오") is None
    assert exclusion_reason(900, "혼합", "아파트") is None
    assert exclusion_reason(100, "분양", "주상복합") == "households"                  # 세대수 미달이 먼저

    monkeypatch.setattr(config, "REGIONS", (config.Region("11440", "마포구"),))
    legacy = copy.deepcopy(COMPLEX)                  # 예전 형식: apt_type 없음, 좌표·연결 정보는 있음
    del legacy["apt_type"]
    legacy.update(kapt_code="LEGACY_MIXED", name="메세나폴리스", apt_seqs=["S9"], alt_lots=["서교동|1"],
                  kakao_place_id="55", geo_v=2, geo_source="place")
    legacy_apt = copy.deepcopy(legacy)
    legacy_apt.update(kapt_code="LEGACY_APT", name="일반단지")
    current = copy.deepcopy(COMPLEX)                 # 새 형식: apt_type 있음 → 다시 받지 않는다
    write_json(config.COMPLEXES_FILE, {"match_version": MATCH_VERSION, "complexes": [legacy, legacy_apt, current]})
    write_json(config.TRADES_DIR / "LEGACY_MIXED.json", {"sales": [], "rents": []})
    monkeypatch.setattr(build_complexes, "fetch_list", lambda key, code: [
        {"kapt_code": c, "name": c, "as3": "아현동"} for c in ("LEGACY_MIXED", "LEGACY_APT", "A13376001")])
    asked = []

    def fake_basic(key, code):
        asked.append(code)
        data = json.loads(KAPT_BASIC_JSON)
        data["response"]["body"]["item"].update(kaptCode=code, kaptName="메세나폴리스" if code == "LEGACY_MIXED" else "일반단지",
                                                codeAptNm="주상복합" if code == "LEGACY_MIXED" else "아파트")
        return parse_basic(json.dumps(data))

    monkeypatch.setattr(build_complexes, "fetch_basic", fake_basic)
    result = build_complexes.build("KEY", None)

    assert sorted(asked) == ["LEGACY_APT", "LEGACY_MIXED"]                       # 분류가 없던 단지만 다시 받음
    assert sorted(c["kapt_code"] for c in result) == ["A13376001", "LEGACY_APT"]
    kept = next(c for c in result if c["kapt_code"] == "LEGACY_APT")
    assert kept["apt_type"] == "아파트"
    # 다시 받아도 좌표·카카오 장소·거래 연결 정보는 이어받는다
    assert (kept["apt_seqs"], kept["alt_lots"], kept["kakao_place_id"], kept["geo_v"], kept["lat"]) == (["S9"], ["서교동|1"], "55", 2, 37.55)
    skipped = json.loads(config.COMPLEXES_SKIPPED_FILE.read_text())["items"]
    assert [(i["kapt_code"], i["reason"], i["apt_type"]) for i in skipped] == [("LEGACY_MIXED", "mixed_use", "주상복합")]
    assert not (config.TRADES_DIR / "LEGACY_MIXED.json").exists()
    assert json.loads(config.COMPLEXES_FILE.read_text())["match_version"] == MATCH_VERSION

    # 다음 재생성에서는 아무것도 다시 받지 않는다
    asked.clear()
    build_complexes.build("KEY", None)
    assert asked == []


def test_always_include_overrides_type_exclusion(monkeypatch):
    """사용자가 남기기로 한 단지는 주상복합·임대 분류나 세대수 미달이어도 남는다."""
    from collector.build_complexes import exclusion_reason

    assert "A12013003" in config.ALWAYS_INCLUDE and "A10024098" in config.ALWAYS_INCLUDE
    assert exclusion_reason(3293, "혼합", "주상복합", "DMC래미안e편한세상", "A12013003") is None
    assert exclusion_reason(959, "분양", "주상복합", "보라매자이 더 포레스트", "A10024098") is None
    assert exclusion_reason(3293, "혼합", "주상복합", "DMC래미안e편한세상", "OTHER") == "mixed_use"
    assert exclusion_reason(100, "분양", "주상복합", "작은곳", "A12013003") is None
    assert "A15704015" in config.ALWAYS_INCLUDE                                       # 염창롯데캐슬 284세대
    assert exclusion_reason(284, "", "", "염창롯데캐슬", "A15704015") is None
    assert exclusion_reason(284, "", "", "염창롯데캐슬", "OTHER") == "households"
    monkeypatch.setattr(config, "ALWAYS_INCLUDE", {})
    assert exclusion_reason(3293, "혼합", "주상복합", "DMC래미안e편한세상", "A12013003") == "mixed_use"


def _sale(key, date_, price, area=84.9, floor=10, cancelled=False):
    return {"key": key, "date": date_, "price": price, "area": area, "floor": floor, "cancelled": cancelled}


def test_recent_sales_list_with_price_change(tmp_data_dir):
    """하단 '최근 변화': 매매만, 최근 14일 동안 발견한 것을 쌓아 보여 주고 직전 거래 대비 변동을 붙인다."""
    from datetime import datetime

    from collector import diff
    from collector.store import KST

    cx = [dict(copy.deepcopy(COMPLEX), kapt_code="A", name="단지A"), dict(copy.deepcopy(COMPLEX), kapt_code="B", name="단지B")]
    write_json(config.TRADES_DIR / "A.json", {"sales": [
        _sale("a4", "2026-11-10", 200000), _sale("a3", "2026-10-01", 190000), _sale("a2", "2026-09-01", 250000, cancelled=True),
        _sale("a1", "2026-08-01", 185000), _sale("a59", "2026-10-20", 150000, area=59.9),
    ]})
    write_json(config.TRADES_DIR / "B.json", {"sales": [_sale("b1", "2026-11-05", 120000, area=59.9)]})
    sales_a = diff._sales_of("A")

    # 직전 거래: 같은 평형, 더 이른 날짜, 해제 건 제외
    assert diff.previous_sale(sales_a, sales_a[0])["key"] == "a3"
    assert diff.previous_sale(sales_a, sales_a[1])["key"] == "a1"          # 해제된 a2 는 건너뜀
    assert diff.previous_sale(sales_a, sales_a[4]) is None                 # 59㎡ 는 첫 거래

    now = datetime(2026, 11, 16, 9, 0, tzinfo=KST)
    events = [
        {"type": "new_sale", "kapt_code": "A", "name": "단지A", "record": sales_a[0]},
        {"type": "new_rent", "kapt_code": "A", "name": "단지A", "record": {"key": "r1", "date": "2026-11-11", "deposit": 9, "monthly": 0, "area": 84.9}},
        {"type": "new_sale", "kapt_code": "B", "name": "단지B", "record": diff._sales_of("B")[0]},
    ]
    recent = diff.recent_sales([], events, cx, now)
    assert [e["record"]["key"] for e in recent] == ["a4", "b1"]            # 전월세는 빠진다
    a4 = recent[0]
    assert (a4["prev_price"], a4["prev_date"], a4["change"], a4["change_pct"]) == (190000, "2026-10-01", 10000, 5.3)
    assert recent[1]["prev_price"] is None and recent[1]["change"] is None  # 직전 거래 없음
    assert a4["detected_at"] == "2026-11-16T09:00:00+09:00"

    # 다음 실행에 새 거래가 없어도 목록은 남고, 같은 거래가 다시 와도 겹치지 않는다
    later = datetime(2026, 11, 20, 9, 0, tzinfo=KST)
    again = diff.recent_sales(recent, [events[0]], cx, later)
    assert [e["record"]["key"] for e in again] == ["a4", "b1"] and again[0]["detected_at"] == "2026-11-20T09:00:00+09:00"
    assert [e["record"]["key"] for e in diff.recent_sales(recent, [], cx, later)] == ["a4", "b1"]
    # 14일이 지나면 빠지고, 마스터에서 빠진 단지의 거래도 빠진다
    assert diff.recent_sales(recent, [], cx, datetime(2026, 12, 1, 9, 0, tzinfo=KST)) == []
    assert [e["kapt_code"] for e in diff.recent_sales(recent, [], cx[:1], later)] == ["A"]

    # 처음 한 번(기록 없음)은 최근 14일 안에 계약된 매매로 채운다
    seeded = diff.recent_sales(None, [], cx, now)
    assert [e["record"]["key"] for e in seeded] == ["a4", "b1"] and seeded[0]["detected_at"] is None
    assert seeded[0]["change"] == 10000

    # 저장하고 다음 실행에서 이어받는다
    saved = diff.save_changes(events, False, cx)
    data = json.loads(config.LATEST_CHANGES_FILE.read_text())
    assert data["count"] == 3 and len(data["events"]) == 3                 # 이번 실행의 전체 이벤트는 그대로 (알림용)
    assert [e["record"]["key"] for e in data["recent_sales"]] == [e["record"]["key"] for e in saved]
    assert all(e["type"] != "new_rent" for e in data["recent_sales"])
    kept = diff.save_changes([], False, cx)
    assert [e["record"]["key"] for e in kept] == [e["record"]["key"] for e in saved]


def test_regions_cover_requested_areas():
    """수집 대상: 기존 지역 + 당산동·문래동(영등포구) + 검단구 아라동."""
    by = config.REGION_BY_CODE
    ydp, geomdan = by["11560"], by["28290"]
    assert all(ydp.accepts_umd(d) for d in ("양평동5가", "당산동", "당산동3가", "당산동6가", "문래동3가", "문래동6가"))
    assert not ydp.accepts_umd("여의도동") and not ydp.accepts_umd("영등포동7가") and not ydp.accepts_umd("신길동")
    assert geomdan.sido == "인천" and geomdan.names == ("검단구", "서구", "서해구") and geomdan.legacy_codes == ("28260",)
    assert geomdan.accepts_umd("원당동") and geomdan.accepts_umd("당하동") and not geomdan.accepts_umd("마전동")
    assert geomdan.is_candidate("원당동") and not geomdan.is_whole("원당동") and not geomdan.whole_district
    # 후보 동의 단지는 행정동이 아라동일 때만 범위 안이다. 행정동을 아직 모르면 판단을 미룬다
    assert geomdan.area_check("원당동", "아라1동", None) is True and geomdan.area_check("원당동", "원당동", None) is False
    assert geomdan.area_check("원당동", None, None) is None and geomdan.area_check("마전동", "아라1동", None) is False
    assert geomdan.out_of_area_reason == "hdong"
    assert all(geomdan.accepts_hdong(d) for d in ("아라동", "아라1동", "아라2동"))
    assert not geomdan.accepts_hdong("원당동") and not geomdan.accepts_hdong("당하동")
    assert by["11440"].accepts_hdong("아무동") and by["11440"].sido == "서울"      # 필터가 없으면 전부 허용


def test_geocode_outside_seoul_and_renamed_district(monkeypatch):
    """인천 검단구: 검색어에 '인천'을 붙이고, 결과가 옛 구 이름(서구)으로 와도 인정한다."""
    from collector import geocode

    queries, answers = [], {}

    def fake_search(rest_key, url, params):
        queries.append((url.rsplit("/", 1)[-1], params.get("query", (params.get("x"), params.get("y")))))
        return answers.get(params.get("query"), answers.get("coord", []) if "coord2regioncode" in url else [])

    monkeypatch.setattr(geocode, "_search", fake_search)
    rec = {"name": "검단신도시푸르지오더베뉴", "sgg_code": "28290", "sgg_name": "검단구", "umd": "원당동", "jibun": "1068",
           "road_address": "인천광역시 서구 이음대로 392"}
    old_name = {"x": "0", "y": "0", "road_address": {"region_2depth_name": "서구", "road_name": "이음대로",
                "main_building_no": "392", "sub_building_no": "", "x": "126.7101", "y": "37.5951"}}
    # 새 이름으로는 결과가 없고 옛 이름으로만 나오는 경우
    answers["인천 서구 이음대로 392"] = [old_name]
    assert geocode.geocode_complex("K", rec) == (37.5951, 126.7101, "road")
    assert queries[:2] == [("address.json", "인천 검단구 이음대로 392"), ("address.json", "인천 서구 이음대로 392")]
    # 다른 구의 같은 도로명은 인정하지 않는다
    answers["인천 서구 이음대로 392"] = [dict(old_name, road_address=dict(old_name["road_address"], region_2depth_name="계양구"))]
    assert geocode.geocode_complex("K", rec) is None

    # 좌표 → 행정동: 법정동(B)이 아니라 행정동(H)을 쓴다
    answers["coord"] = [{"region_type": "B", "region_3depth_name": "원당동"}, {"region_type": "H", "region_3depth_name": "아라1동"}]
    assert geocode.admin_dong("K", 37.5951, 126.7101) == "아라1동"
    answers["coord"] = [{"region_type": "B", "region_3depth_name": "원당동"}]
    assert geocode.admin_dong("K", 37.5951, 126.7101) is None
    assert geocode.admin_dong("K", None, None) is None


def test_admin_dong_filter_in_build(monkeypatch, tmp_data_dir):
    """검단구: 원당동·당하동 단지 가운데 좌표가 아라동 안에 있는 단지만 남긴다."""
    from collector import build_complexes
    from collector.kapt_api import parse_basic

    from .test_parsing import KAPT_BASIC_JSON

    geomdan = config.REGION_BY_CODE["28290"]
    monkeypatch.setattr(config, "REGIONS", (geomdan,))
    lists = {"28290": [], "28260": [
        {"kapt_code": "ARA1", "name": "아라단지", "as3": "원당동"}, {"kapt_code": "OUT1", "name": "원당구도심", "as3": "원당동"},
        {"kapt_code": "FAIL", "name": "조회실패", "as3": "당하동"}, {"kapt_code": "CHEONGRA", "name": "청라단지", "as3": "청라동"},
    ]}
    asked_lists, asked_basic, asked_dong = [], [], []
    monkeypatch.setattr(build_complexes, "fetch_list", lambda key, code: (asked_lists.append(code), lists[code])[1])

    def fake_basic(key, code):
        asked_basic.append(code)
        data = json.loads(KAPT_BASIC_JSON)
        data["response"]["body"]["item"].update(kaptCode=code, kaptName=code, kaptdaCnt=800, codeAptNm="아파트",
                                                kaptAddr="인천광역시 검단구 원당동 1068 단지", doroJuso="인천광역시 검단구 이음대로 392")
        return parse_basic(json.dumps(data))

    monkeypatch.setattr(build_complexes, "fetch_basic", fake_basic)
    monkeypatch.setattr(build_complexes, "geocode_complex", lambda key, rec: (37.59, 126.71, "road"))
    monkeypatch.setattr(build_complexes, "find_kakao_place", lambda *a: None)
    dongs = {"ARA1": "아라1동", "OUT1": "원당동", "FAIL": None}
    monkeypatch.setattr(build_complexes, "admin_dong", lambda key, lat, lng: None)

    def fake_dong_by_record(key, lat, lng):
        raise AssertionError("record 별로 바꿔 끼운다")

    # admin_dong 은 좌표만 받으므로, 단지별로 다른 답을 주기 위해 좌표를 단지마다 다르게 만든다
    coords = {"ARA1": 37.591, "OUT1": 37.592, "FAIL": 37.593}
    monkeypatch.setattr(build_complexes, "geocode_complex", lambda key, rec: (coords[rec["kapt_code"]], 126.71, "road"))
    by_lat = {v: k for k, v in coords.items()}
    monkeypatch.setattr(build_complexes, "admin_dong", lambda key, lat, lng: (asked_dong.append(by_lat[lat]), dongs[by_lat[lat]])[1])

    result = build_complexes.build("KEY", "REST")
    assert asked_lists == ["28290", "28260"]                        # 새 코드가 비어 옛 코드로 다시 조회
    assert sorted(asked_basic) == ["ARA1", "FAIL", "OUT1"]          # 청라동은 법정동 필터에서 먼저 빠짐
    assert [c["kapt_code"] for c in result] == ["ARA1"]
    assert result[0]["hdong"] == "아라1동" and result[0]["sgg_code"] == "28290" and result[0]["sgg_name"] == "검단구"
    skipped = {i["kapt_code"]: (i["reason"], i.get("hdong")) for i in json.loads(config.COMPLEXES_SKIPPED_FILE.read_text())["items"]}
    assert skipped == {"OUT1": ("hdong", "원당동"), "FAIL": ("not_fetched", None), "CHEONGRA": ("umd", None)}

    # 다음 재생성: 범위 밖으로 확인된 단지는 다시 조회하지 않고, 실패했던 단지만 다시 시도한다
    asked_basic.clear(); asked_dong.clear()
    dongs["FAIL"] = "아라2동"
    result = build_complexes.build("KEY", "REST")
    assert asked_basic == ["FAIL"] and asked_dong == ["FAIL"]
    assert sorted(c["kapt_code"] for c in result) == ["ARA1", "FAIL"]


def test_short_address_for_any_province():
    from collector.summary import short_address

    assert short_address("인천광역시 검단구 이음대로 392") == "검단구 이음대로 392"
    assert short_address("서울특별시 영등포구 당산로 214") == "영등포구 당산로 214"
    assert short_address("경기도 성남시 분당구 판교로 1") == "성남시 분당구 판교로 1"
    assert short_address("영등포구 당산로 214") == "영등포구 당산로 214"


def test_station_radius_region():
    """강서구: 염창동은 전체, 그 밖의 후보 동은 발산역 반경 1km 안의 단지만."""
    gangseo = config.REGION_BY_CODE["11500"]
    st = gangseo.stations[0]
    assert (st.name, st.radius_m) == ("발산역", 1000) and gangseo.out_of_area_reason == "far"
    assert gangseo.area_check("염창동", None, None) is True                       # 전체 포함 동은 거리와 무관
    assert gangseo.area_check("내발산동", None, {"발산역": 430}) is True
    assert gangseo.area_check("마곡동", None, {"발산역": 1000}) is True             # 경계 포함
    assert gangseo.area_check("화곡동", None, {"발산역": 1001}) is False
    assert gangseo.area_check("등촌동", None, None) is None                        # 거리를 아직 모름
    assert gangseo.area_check("방화동", None, {"발산역": 100}) is False             # 후보 동이 아님
    # 다른 지역은 그대로
    assert config.REGION_BY_CODE["11440"].area_check("아현동", None, None) is True
    assert config.REGION_BY_CODE["11560"].area_check("당산동3가", None, None) is True
    assert config.REGION_BY_CODE["11560"].area_check("여의도동", None, None) is False


def test_find_station(monkeypatch):
    from collector import geocode

    seen = {}

    def fake_search(rest_key, url, params):
        seen.update(params)
        return [
            {"place_name": "발산역 5호선 9번출구", "address_name": "서울 강서구 마곡동 1", "x": "1", "y": "1", "category_group_code": "SW8"},
            {"place_name": "발산역", "address_name": "부산 어딘가", "x": "2", "y": "2"},
            {"place_name": "신발산역 1호선", "address_name": "서울 강서구 마곡동 2", "x": "3", "y": "3"},
            {"place_name": "발산역 5호선", "address_name": "서울 강서구 마곡동 727-1466", "road_address_name": "서울 강서구 공항대로 지하 267", "x": "126.8376", "y": "37.5586"},
        ]

    monkeypatch.setattr(geocode, "_search", fake_search)
    # 출구·다른 지역·이름만 비슷한 역은 건너뛰고 역 자체만 고른다
    found = geocode.find_station("K", "서울", ("강서구",), "발산역")
    assert seen["category_group_code"] == "SW8" and seen["query"] == "서울 발산역"
    assert found == (37.5586, 126.8376)
    monkeypatch.setattr(geocode, "_search", lambda *a: [])
    assert geocode.find_station("K", "서울", ("강서구",), "발산역") is None


def test_station_filter_in_build_and_trade_scope(monkeypatch, tmp_data_dir):
    """발산역 반경으로 단지를 가려내고, 거래는 단지가 남은 동만 본다."""
    from collector import build_complexes, collect_trades, molit_api
    from collector.kapt_api import parse_basic

    from .test_parsing import KAPT_BASIC_JSON

    gangseo = config.REGION_BY_CODE["11500"]
    monkeypatch.setattr(config, "REGIONS", (gangseo,))
    listing = [{"kapt_code": c, "name": c, "as3": d} for c, d in
               (("NEAR", "내발산동"), ("FAR", "화곡동"), ("YC", "염창동"), ("BANGHWA", "방화동"))]
    monkeypatch.setattr(build_complexes, "fetch_list", lambda key, code: listing)
    dong = {c["kapt_code"]: c["as3"] for c in listing}
    asked = []

    def fake_basic(key, code):
        asked.append(code)
        data = json.loads(KAPT_BASIC_JSON)
        data["response"]["body"]["item"].update(kaptCode=code, kaptName=code, kaptdaCnt=800, codeAptNm="아파트",
                                                kaptAddr=f"서울특별시 강서구 {dong[code]} 10 단지", doroJuso="서울특별시 강서구 공항대로 1")
        return parse_basic(json.dumps(data))

    monkeypatch.setattr(build_complexes, "fetch_basic", fake_basic)
    station = (37.5586, 126.8376)
    coords = {"NEAR": (37.5560, 126.8376), "FAR": (37.5400, 126.8376), "YC": (37.5560, 126.8740)}   # 약 290m, 2km, 3km
    monkeypatch.setattr(build_complexes, "geocode_complex", lambda key, rec: (*coords[rec["kapt_code"]], "road"))
    monkeypatch.setattr(build_complexes, "find_kakao_place", lambda *a: None)
    station_calls = []
    monkeypatch.setattr(build_complexes, "find_station", lambda key, sido, names, name: (station_calls.append(name), station)[1])

    result = build_complexes.build("KEY", "REST")
    assert sorted(asked) == ["FAR", "NEAR", "YC"]                       # 방화동은 후보가 아니라 받지 않는다
    assert sorted(c["kapt_code"] for c in result) == ["NEAR", "YC"]     # 염창동은 멀어도 포함, 화곡동의 먼 단지는 제외
    near = next(c for c in result if c["kapt_code"] == "NEAR")
    assert 250 < near["station_dists"]["발산역"] < 330
    assert "station_dists" not in next(c for c in result if c["kapt_code"] == "YC")     # 전체 포함 동은 거리를 재지 않는다
    master = json.loads(config.COMPLEXES_FILE.read_text())
    assert master["stations"] == {"11500:발산역": [37.5586, 126.8376]} and station_calls == ["발산역"]
    skipped = {i["kapt_code"]: i for i in json.loads(config.COMPLEXES_SKIPPED_FILE.read_text())["items"]}
    assert skipped["FAR"]["reason"] == "far" and 1900 < skipped["FAR"]["station_dists"]["발산역"] < 2200
    assert skipped["BANGHWA"]["reason"] == "umd"

    # 다음 재생성: 먼 단지와 역 좌표는 다시 조회하지 않는다
    asked.clear(); station_calls.clear()
    result = build_complexes.build("KEY", "REST")
    assert asked == [] and station_calls == [] and sorted(c["kapt_code"] for c in result) == ["NEAR", "YC"]

    # 거래: 후보 동은 단지가 남은 동(내발산동)만 본다. 화곡동 거래는 연결 못 한 거래로 쌓이지 않는다
    def sale(umd, jibun, name):
        s = molit_api.parse_sales(SALE_XML)[0][0]
        s.umd, s.jibun, s.apt_name, s.apt_seq, s.road_name, s.road_no = umd, jibun, name, f"11500-{name}", "", ""
        s.key = f"{name}|{umd}"
        return s

    monkeypatch.setattr(collect_trades, "fetch_sales", lambda k, lawd, ym: [
        sale("내발산동", "10", "NEAR"), sale("내발산동", "999", "내발산의다른단지"), sale("화곡동", "10", "FAR"),
        sale("염창동", "10", "YC"), sale("염창동", "777", "염창의작은단지"), sale("방화동", "1", "방화"),
    ])
    monkeypatch.setattr(collect_trades, "fetch_rents", lambda k, lawd, ym: [])
    out = collect_trades.collect("KEY", ["202610"])
    assert sorted(out["sales_by"]) == ["NEAR", "YC"]
    unmatched = {i["where"].split("|")[1] for i in json.loads(config.UNMATCHED_FILE.read_text())["items"]}
    assert unmatched == {"내발산동", "염창동"}                               # 화곡동·방화동 거래는 아예 보지 않는다


def test_kakao_outage_does_not_abort_build(monkeypatch, tmp_data_dir):
    """카카오 연결이 끊겨도 단지 마스터 생성이 멈추지 않는다. 실패한 단지는 다음 재생성에서 다시 시도한다.

    실제로 발산역 지역을 추가하던 실행이 카카오 연결 시간 초과 한 번으로 통째로 실패했다.
    """
    from collector import build_complexes
    from collector.http import ApiError
    from collector.kapt_api import parse_basic

    from .test_parsing import KAPT_BASIC_JSON

    gangseo = config.REGION_BY_CODE["11500"]
    monkeypatch.setattr(config, "REGIONS", (gangseo,))
    listing = [{"kapt_code": c, "name": c, "as3": d} for c, d in (("YC", "염창동"), ("NEAR", "내발산동"), ("BAD", "등촌동"))]
    monkeypatch.setattr(build_complexes, "fetch_list", lambda key, code: listing)
    dong = {c["kapt_code"]: c["as3"] for c in listing}

    def fake_basic(key, code):
        data = json.loads(KAPT_BASIC_JSON)
        data["response"]["body"]["item"].update(kaptCode=code, kaptName=code, kaptdaCnt=800, codeAptNm="아파트",
                                                kaptAddr=f"서울특별시 강서구 {dong[code]} 10 단지", doroJuso="서울특별시 강서구 공항대로 1")
        return parse_basic(json.dumps(data))

    monkeypatch.setattr(build_complexes, "fetch_basic", fake_basic)
    down = {"BAD"}

    def flaky_geocode(key, rec):
        if rec["kapt_code"] in down:
            raise ApiError("재시도 후에도 실패: dapi.kakao.com connect timeout")
        return (37.5560, 126.8376, "road")

    monkeypatch.setattr(build_complexes, "geocode_complex", flaky_geocode)
    monkeypatch.setattr(build_complexes, "find_kakao_place", lambda *a: None)
    monkeypatch.setattr(build_complexes, "find_station", lambda *a: (37.5586, 126.8376))

    result = build_complexes.build("KEY", "REST")                     # 예외 없이 끝나야 한다
    assert sorted(c["kapt_code"] for c in result) == ["NEAR", "YC"]
    skipped = {i["kapt_code"]: i["reason"] for i in json.loads(config.COMPLEXES_SKIPPED_FILE.read_text())["items"]}
    assert skipped == {"BAD": "not_fetched"}                          # 범위 안인지 모르니 이번에는 보류

    # 다음 재생성에서 다시 시도해 들어온다
    down.clear()
    result = build_complexes.build("KEY", "REST")
    assert sorted(c["kapt_code"] for c in result) == ["BAD", "NEAR", "YC"]


def test_kakao_guard_stops_after_repeated_failures(monkeypatch):
    from collector.build_complexes import KakaoGuard
    from collector.http import ApiError

    guard, calls = KakaoGuard(), []

    def fail():
        calls.append(1)
        raise ApiError("down")

    assert guard.run(lambda: 5) == 5
    for _ in range(config.KAKAO_MAX_CONSECUTIVE_FAILURES):
        assert guard.run(fail) is None
    assert guard.stopped and len(calls) == config.KAKAO_MAX_CONSECUTIVE_FAILURES
    assert guard.run(fail) is None and len(calls) == config.KAKAO_MAX_CONSECUTIVE_FAILURES   # 멈춘 뒤에는 부르지 않는다
    # 중간에 성공하면 연속 실패 수가 초기화된다
    g2 = KakaoGuard()
    g2.run(fail); g2.run(lambda: 1); g2.run(fail)
    assert not g2.stopped and g2.errors == 2


def test_always_include_small_complex_is_refetched_and_kept(monkeypatch, tmp_data_dir):
    """세대수 미달로 저장돼 있던 단지도 ALWAYS_INCLUDE 에 넣으면 다음 재생성에서 들어온다."""
    from collector import build_complexes
    from collector.kapt_api import parse_basic

    from .test_parsing import KAPT_BASIC_JSON

    monkeypatch.setattr(config, "REGIONS", (config.REGION_BY_CODE["11500"],))
    write_json(config.COMPLEXES_SKIPPED_FILE, {"items": [
        {"kapt_code": "A15704015", "name": "염창롯데캐슬", "sgg_name": "강서구", "umd": "염창동", "households": 284,
         "ho_count": 284, "sale_type": "", "apt_type": "", "address": "서울특별시 강서구 염창동 272-11 염창롯데캐슬", "reason": "households"},
    ]})
    monkeypatch.setattr(build_complexes, "fetch_list", lambda key, code: [{"kapt_code": "A15704015", "name": "염창롯데캐슬", "as3": "염창동"}])

    def fake_basic(key, code):
        data = json.loads(KAPT_BASIC_JSON)
        data["response"]["body"]["item"].update(kaptCode=code, kaptName="염창롯데캐슬", kaptdaCnt=284, codeAptNm="아파트", codeSaleNm="분양",
                                                kaptAddr="서울특별시 강서구 염창동 272-11 염창롯데캐슬", doroJuso="서울특별시 강서구 공항대로65길 21")
        return parse_basic(json.dumps(data))

    monkeypatch.setattr(build_complexes, "fetch_basic", fake_basic)
    result = build_complexes.build("KEY", None)
    assert [(c["kapt_code"], c["households"], c["jibun"]) for c in result] == [("A15704015", 284, "272-11")]
    assert json.loads(config.COMPLEXES_SKIPPED_FILE.read_text())["items"] == []
