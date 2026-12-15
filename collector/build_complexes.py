"""단지 마스터(data/complexes.json) 생성.

1) K-apt 단지 목록(시군구별) → 2) 기본정보(세대수·주소) → 3) 세대수·법정동 필터 → 4) 좌표 변환.

K-apt 기본정보 API 는 느리고(건당 1~2초) 일일 한도가 있어 호출을 아낀다.
- 이미 마스터에 있는 단지, 지난번에 세대수 미달로 확인된 단지는 다시 조회하지 않는다 (full=True 면 전부 다시 조회).
- 일일 한도를 넘으면 받은 데까지만 저장하고 나머지는 "not_fetched" 로 남긴다. 다음 실행에서 이어서 받는다.
제외한 단지와 그 이유는 data/complexes_skipped.json 에 남긴다.
"""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor

from . import config
from .geocode import GEO_VERSION, admin_dong, distance_m, find_kakao_place, find_station, geocode_complex
from .http import ApiError, QuotaExceeded
from .kapt_api import fetch_basic, fetch_list
from .store import now_iso, read_json, write_json

log = logging.getLogger(__name__)

REASONS = ("households", "rental", "mixed_use", "hdong", "far", "umd", "no_basic", "not_fetched")
CACHED_REASONS = ("households", "rental", "mixed_use", "hdong", "far")  # 기본정보를 이미 받아 판단이 끝난 경우
# 기본정보를 다시 받아도 이어받는 값 (좌표, 카카오 장소, 거래 연결 정보)
KEEP_KEYS = ("lat", "lng", "apt_seqs", "alt_lots", "kakao_place_id", "kakao_place_name",
             "geo_v", "geo_source", "addr_lat", "addr_lng", "addr_source", "place_dist", "hdong", "station_dists")
_QUOTA = object()


def _skip(entry: dict, region, reason: str, basic=None) -> dict:
    return {
        "kapt_code": entry["kapt_code"],
        "name": (basic.name if basic else "") or entry.get("name", ""),
        "sgg_name": region.name,
        "umd": (basic.umd if basic else "") or entry.get("as3", ""),
        "households": basic.households if basic else None,
        "ho_count": basic.ho_count if basic else None,
        "sale_type": basic.sale_type if basic else "",
        "apt_type": basic.apt_type if basic else "",
        "address": basic.address if basic else "",
        "reason": reason,
    }


def _skip_record(record: dict, reason: str) -> dict:
    """이미 마스터에 있던 단지를 제외할 때 (예: 임대 단지 제외 규칙이 새로 생김)."""
    return {
        "kapt_code": record["kapt_code"], "name": record.get("name", ""), "sgg_name": record.get("sgg_name", ""),
        "umd": record.get("umd", ""), "households": record.get("households"), "ho_count": record.get("ho_count"),
        "sale_type": record.get("sale_type", ""), "apt_type": record.get("apt_type", ""),
        "hdong": record.get("hdong"), "station_dists": record.get("station_dists"),
        "address": record.get("address", ""), "reason": reason,
    }


def exclusion_reason(households: int | None, sale_type: str, apt_type: str = "", name: str = "", code: str = "") -> str | None:
    """세대수·분양형태·단지 분류로 제외할지 판단. 제외하지 않으면 None.

    config.ALWAYS_INCLUDE 에 있는 단지는 이 기준들을 모두 건너뛴다 (대상 지역 기준은 따로 적용된다).
    """
    if code and code in config.ALWAYS_INCLUDE:
        return None
    if households is not None and households < config.MIN_HOUSEHOLDS:
        return "households"
    if (sale_type or "") in config.EXCLUDE_SALE_TYPES:
        return "rental"
    # 분류가 주상복합이거나, 분류가 비어 있어도 이름에 적혀 있는 경우 (예: "동작상떼빌주상복합")
    if any(t in (apt_type or "") or t in (name or "") for t in config.EXCLUDE_APT_TYPES):
        return "mixed_use"
    return None


def _reason_of(item: dict, region=None) -> str | None:
    reason = exclusion_reason(item.get("households"), item.get("sale_type", ""), item.get("apt_type", ""),
                              item.get("name", ""), item.get("kapt_code", ""))
    if reason:
        return reason
    # 행정동·역 거리로 범위를 정한 지역: 이미 조회해 둔 값으로 범위 밖이 확인되면 제외
    if region is not None and region.area_check(item.get("umd", ""), item.get("hdong"), item.get("station_dists")) is False:
        return region.out_of_area_reason
    return None


def build(service_key: str, kakao_rest_key: str | None, geocode: bool = True, full: bool = False) -> list[dict]:
    existing = {} if full else {c["kapt_code"]: c for c in read_json(config.COMPLEXES_FILE, {}).get("complexes", [])}
    # 지난번에 기본정보를 받아 제외로 판단한 단지. 기준이 바뀌었을 수 있으니 판단은 지금 기준으로 다시 한다.
    known_skipped = {} if full else {
        i["kapt_code"]: i
        for i in read_json(config.COMPLEXES_SKIPPED_FILE, {}).get("items", [])
        if i.get("reason") in CACHED_REASONS and i.get("households") is not None
    }
    coords_cache = {c["kapt_code"]: c for c in read_json(config.COMPLEXES_FILE, {}).get("complexes", [])}

    result: list[dict] = []
    skipped_items: list[dict] = []
    listed: dict[str, int] = {}

    # 1) 목록 + 법정동(as3) 1차 필터 (예: 강서구는 염창동만). 이미 아는 단지는 조회하지 않는다.
    todo: list[tuple] = []
    for region in config.REGIONS:
        entries = fetch_list(service_key, region.code)
        for legacy in region.legacy_codes:
            if entries:
                break
            # 구가 새로 생긴 지역: 새 코드에 아직 단지가 없으면 옛 코드 목록에서 찾는다 (아래 법정동 필터로 걸러진다)
            log.warning("%s(%s) 단지 목록이 비어 옛 코드 %s 로 다시 조회합니다.", region.name, region.code, legacy)
            entries = fetch_list(service_key, legacy)
        listed[region.name] = len(entries)
        for entry in entries:
            code = entry["kapt_code"]
            if entry.get("as3") and not region.accepts_umd(entry["as3"]):
                skipped_items.append(_skip(entry, region, "umd"))
            elif code in existing and _reason_of(existing[code], region):
                skipped_items.append(_skip_record(existing[code], _reason_of(existing[code], region)))
            elif code in existing and "apt_type" in existing[code]:
                record = dict(existing[code])
                record.setdefault("ho_count", None)
                result.append(record)
            elif code in known_skipped and _reason_of(known_skipped[code], region):
                item = dict(known_skipped[code])
                item.setdefault("sale_type", "")
                item.setdefault("apt_type", "")
                item["reason"] = _reason_of(item, region)
                skipped_items.append(item)
            else:
                # 처음 보는 단지이거나, 예전에 받아 둔 정보에 단지 분류(apt_type)가 없는 단지 → 기본정보를 받는다
                todo.append((region, entry))
    log.info("단지 목록 %s | 재사용 %d, 이미 확인된 제외 %d, 새로 조회 %d",
             listed, len(result), sum(1 for i in skipped_items if i["reason"] in CACHED_REASONS), len(todo))

    # 2) 기본정보 조회. 일일 한도를 넘으면 남은 것은 건너뛴다.
    quota_hit = threading.Event()

    def load(pair):
        if quota_hit.is_set():
            return _QUOTA
        try:
            return fetch_basic(service_key, pair[1]["kapt_code"])
        except QuotaExceeded as exc:
            if not quota_hit.is_set():
                log.warning("K-apt 기본정보 일일 한도 초과: %s", exc)
            quota_hit.set()
            return _QUOTA

    workers = max(1, config.BASIC_WORKERS)
    if workers == 1:
        basics = []
        for n, pair in enumerate(todo, 1):
            basics.append(load(pair))
            if n % 50 == 0:
                log.info("기본정보 %d/%d", n, len(todo))
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            basics = list(pool.map(load, todo))

    # 3) 세대수·법정동 필터
    for (region, entry), basic in zip(todo, basics):
        if basic is _QUOTA:
            skipped_items.append(_skip(entry, region, "not_fetched"))
            continue
        if basic is None:
            log.warning("기본정보 없음: %s %s", entry["kapt_code"], entry.get("name"))
            skipped_items.append(_skip(entry, region, "no_basic"))
            continue
        reason = exclusion_reason(basic.households, basic.sale_type, basic.apt_type, basic.name, entry["kapt_code"])
        if reason:
            skipped_items.append(_skip(entry, region, reason, basic))
            continue
        umd = basic.umd or entry.get("as3", "")
        if not region.accepts_umd(umd):
            skipped_items.append(_skip(entry, region, "umd", basic))
            continue
        record = basic.to_dict()
        record.update({
            "umd": umd,
            "sgg_code": region.code,
            "sgg_name": region.name,
            "lat": None,
            "lng": None,
            "apt_seqs": [],
        })
        prev = coords_cache.get(entry["kapt_code"])
        if prev:
            record.update({k: prev[k] for k in KEEP_KEYS if k in prev})
        result.append(record)

    # 4) 좌표와 카카오맵 장소. 방식(GEO_VERSION)이 같고 이미 구한 단지는 건너뛴다.
    if geocode and kakao_rest_key:
        todo_geo = [r for r in result if full or r.get("lat") is None or r.get("geo_v") != GEO_VERSION]
        kakao = KakaoGuard()
        for record in todo_geo:
            kakao.run(lambda: locate(kakao_rest_key, record), record["name"])
        sources = {}
        for r in result:
            sources[r.get("geo_source", "?")] = sources.get(r.get("geo_source", "?"), 0) + 1
        log.info("좌표: 이번에 %d곳 다시 구함, 출처별 %s, 카카오 장소 %d/%d",
                 len(todo_geo), sources, sum(1 for r in result if r.get("kakao_place_id")), len(result))

        # 5) 행정동·역 거리로 범위를 정한 지역 (예: 검단구 아라동, 발산역 반경 1km). 후보 법정동의 단지를 가려낸다.
        stations = dict(read_json(config.COMPLEXES_FILE, {}).get("stations") or {})
        kept = []
        for record in result:
            region = config.REGION_BY_CODE.get(record.get("sgg_code", ""))
            if region is None or region.is_whole(record.get("umd", "")):
                kept.append(record)
                continue
            if region.hdong_filter and not record.get("hdong"):
                record["hdong"] = kakao.run(lambda: admin_dong(kakao_rest_key, record.get("lat"), record.get("lng")), record["name"])
            if region.stations and record.get("lat") is not None:
                dists = {}
                for st in region.stations:
                    key = f"{region.code}:{st.name}"
                    if key not in stations:
                        found = kakao.run(lambda: find_station(kakao_rest_key, region.sido, region.names, st.name), st.name)
                        if found:
                            stations[key] = list(found)
                            log.info("%s 좌표: %s", st.name, found)
                        else:
                            log.warning("역 좌표를 찾지 못했습니다: %s %s", region.name, st.name)
                    if key in stations:
                        dists[st.name] = distance_m(stations[key][0], stations[key][1], record["lat"], record["lng"])
                record["station_dists"] = dists if len(dists) == len(region.stations) else None
            verdict = region.area_check(record.get("umd", ""), record.get("hdong"), record.get("station_dists"))
            if verdict is None:
                log.warning("범위 안인지 확인하지 못해 이번에는 제외합니다: %s", record["name"])
                skipped_items.append(_skip_record(record, "not_fetched"))
            elif verdict is False:
                skipped_items.append(_skip_record(record, region.out_of_area_reason))
            else:
                kept.append(record)
        if len(kept) != len(result):
            log.info("행정동·역 거리 범위 밖 단지 %d곳 제외", len(result) - len(kept))
        result = kept
        station_coords = stations
    else:
        station_coords = dict(read_json(config.COMPLEXES_FILE, {}).get("stations") or {})

    skipped = dict.fromkeys(REASONS, 0)
    for item in skipped_items:
        skipped[item["reason"]] += 1

    result.sort(key=lambda r: (r["sgg_code"], r["umd"], r["name"]))
    master = {"generated_at": now_iso(), "count": len(result), "listed": listed, "skipped": skipped,
              "stations": station_coords, "complexes": result}
    # 연결 규칙 버전을 지우면 다음 수집이 "규칙이 바뀌었다"고 보고 전체 기간을 다시 받는다. 그대로 넘긴다.
    previous_version = read_json(config.COMPLEXES_FILE, {}).get("match_version")
    if previous_version is not None:
        master["match_version"] = previous_version
    write_json(config.COMPLEXES_FILE, master)
    # 세대수 미달은 큰 것부터 보이게 정렬 (300세대 근처에서 잘못 빠진 단지를 찾기 쉽도록)
    skipped_items.sort(key=lambda i: (i["reason"], i["sgg_name"], -(i["households"] or 0), i["name"]))
    write_json(config.COMPLEXES_SKIPPED_FILE, {
        "generated_at": now_iso(),
        "note": "단지 마스터에서 제외한 단지. reason: households=세대수 미달, rental=임대 단지, mixed_use=주상복합, "
                "umd=대상 법정동이 아님, hdong=대상 행정동이 아님(예: 원당동이지만 아라동 밖), "
                "far=역 반경 밖(station_dists 는 역까지 직선거리 m), "
                "no_basic=기본정보 없음, not_fetched=일일 한도 초과로 아직 확인 못함(다음 실행에서 이어서 받음)",
        "min_households": config.MIN_HOUSEHOLDS,
        "exclude_sale_types": list(config.EXCLUDE_SALE_TYPES),
        "exclude_apt_types": list(config.EXCLUDE_APT_TYPES),
        "items": skipped_items,
    })
    log.info("마스터 %d개 저장 (제외: %s)", len(result), skipped)
    removed = remove_orphan_trades({r["kapt_code"] for r in result})
    if removed:
        log.info("마스터에서 빠진 단지의 거래 파일 %d개를 지웠습니다.", removed)
    if skipped["not_fetched"]:
        log.warning("%d개 단지를 이번에 확인하지 못했습니다 (일일 한도 초과 또는 행정동 조회 실패). "
                    "'단지 마스터 다시 만들기'로 다시 실행하면 이어서 받습니다.", skipped["not_fetched"])
    return result


def remove_orphan_trades(valid_codes: set[str]) -> int:
    """마스터에 없는 단지의 거래 파일을 지운다 (단지가 제외된 뒤 남은 파일)."""
    if not valid_codes or not config.TRADES_DIR.exists():
        return 0
    removed = 0
    for path in config.TRADES_DIR.glob("*.json"):
        if path.stem not in valid_codes:
            path.unlink()
            removed += 1
    return removed


class KakaoGuard:
    """카카오 호출을 감싸, 일시 오류가 실행 전체를 멈추지 않게 한다.

    - 호출이 실패하면 경고만 남기고 None 을 돌려준다. 그 단지는 이번에 좌표·행정동·역 거리를 모르는 채로
      남고(geo_v 를 적지 않음), 다음 "단지 마스터 다시 만들기"에서 다시 시도된다.
    - 연달아 KAKAO_MAX_CONSECUTIVE_FAILURES 번 실패하면 서버 장애로 보고, 이번 실행의 남은 카카오 호출을 건너뛴다.
    """

    def __init__(self):
        self.failures = 0
        self.errors = 0
        self.stopped = False

    def run(self, fn, label: str = ""):
        if self.stopped:
            return None
        try:
            out = fn()
        except ApiError as exc:
            self.failures += 1
            self.errors += 1
            log.warning("카카오 조회 실패 (%s): %s", label, exc)
            if self.failures >= config.KAKAO_MAX_CONSECUTIVE_FAILURES:
                self.stopped = True
                log.warning("카카오 조회가 %d번 연달아 실패해 이번 실행에서는 멈춥니다. 다음 실행에서 이어서 합니다.", self.failures)
            return None
        self.failures = 0
        return out


def locate(kakao_rest_key: str, record: dict) -> None:
    """단지의 핀 좌표와 카카오맵 장소를 구해 record 에 적는다.

    1) 주소로 좌표를 구한다 (도로명 → 지번 → 단지명, 돌아온 주소가 맞을 때만 인정).
    2) 그 근처에서 카카오맵 장소를 찾는다.
    3) 핀은 장소 좌표에 둔다. 주소 좌표는 주소가 붙은 건물 한 동을 가리키지만,
       장소 좌표는 지도에 단지 이름이 표시되는 자리라 지도와 더 잘 맞는다. 장소가 없으면 주소 좌표.
    두 좌표 사이 거리(place_dist)를 남겨 나중에 점검할 수 있게 한다.
    """
    addr = geocode_complex(kakao_rest_key, record)
    if addr is None:
        log.warning("좌표 변환 실패: %s %s", record["name"], record.get("road_address"))
        record.setdefault("lat", None)
        record.setdefault("lng", None)
        record["geo_source"] = "none"
        return
    addr_lat, addr_lng, source = addr
    place = find_kakao_place(kakao_rest_key, record["name"], record["road_address"], addr_lat, addr_lng)
    record["addr_lat"], record["addr_lng"], record["addr_source"] = addr_lat, addr_lng, source
    record["kakao_place_id"] = place["id"] if place else ""
    record["kakao_place_name"] = place["name"] if place else ""
    if place:
        record["lat"], record["lng"] = place["lat"], place["lng"]
        record["geo_source"] = "place" if place["same_road"] else "place_near"
        record["place_dist"] = distance_m(addr_lat, addr_lng, place["lat"], place["lng"])
    else:
        record["lat"], record["lng"] = addr_lat, addr_lng
        record["geo_source"] = source
        record["place_dist"] = None
    if source != "road":
        log.warning("도로명 주소로 좌표를 못 구해 %s 로 대신함: %s %s", source, record["name"], record.get("road_address"))
    record["geo_v"] = GEO_VERSION
