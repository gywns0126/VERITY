"""둥지 브리핑 색인 — 계약 가드 (2026-08-21).

PM 요청: 회원이 둥지에 보유한 종목의 최근 공시 + 국민연금 보유 여부를 둥지에서 보이게.
설계: 회원별 서버 발행이 아니라 **전역 티커 색인 1개** + 브라우저가 본인 티커만 조회.

🚨 지키는 계약 3개
 1. 색인은 압축돼야 한다 — 원본 피드(US 4.1MB + KR 862KB)를 브라우저가 못 받는다
 2. 자기신고 — 색인 미등재와 공시 부재를 구분하고 수집 범위의 한계를 설명한다
 3. 🚨 국민연금 배지는 **없을 때 아무것도 안 그린다** — 원천이 5% 대량보유 공시라
    부재는 "미보유" 가 아니라 "5% 미만" 이다. "미보유" 라고 쓰면 거짓이 된다
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
IDX = ROOT / "data" / "nest_briefing_index.json"
SRC = ROOT / "api" / "builders" / "nest_briefing_index_builder.py"


def test_builder_caps_window_and_per_ticker():
    s = SRC.read_text(encoding="utf-8")
    assert "WINDOW_DAYS" in s and "MAX_PER_TICKER" in s, "크기 방어 상한이 사라졌다"


@pytest.mark.parametrize("market", ["KR", "US"])
@pytest.mark.parametrize("broken", [None, {}, {"items": None}, {"items": {}},
    {"items": [None]}, {"items": [{"ticker": "A"}]},
    {"items": [{"ticker": "A", "disclosures": [None]}]}])
def test_missing_or_invalid_feed_preserves_previous_index(monkeypatch, tmp_path, market, broken):
    from api.builders import nest_briefing_index_builder as b
    paths = {m: tmp_path / f"{m}.json" for m in ("KR", "US")}
    for m, path in paths.items():
        if m != market:
            path.write_text(json.dumps({"items": []}))
        elif broken is not None:
            path.write_text(json.dumps(broken))
    out = tmp_path / "index.json"
    out.write_text("previous-good")
    monkeypatch.setattr(b, "KR_FEED", str(paths["KR"]))
    monkeypatch.setattr(b, "US_FEED", str(paths["US"]))
    monkeypatch.setattr(b, "OUT_PATH", str(out))
    assert b.main() == 1
    assert out.read_text() == "previous-good"


def test_valid_empty_sources_are_zero_without_claiming_no_disclosures(monkeypatch, tmp_path):
    from api.builders import nest_briefing_index_builder as b
    feed = tmp_path / "empty.json"
    feed.write_text(json.dumps({"items": []}))
    out = tmp_path / "index.json"
    monkeypatch.setattr(b, "KR_FEED", str(feed))
    monkeypatch.setattr(b, "US_FEED", str(feed))
    monkeypatch.setattr(b, "OUT_PATH", str(out))
    assert b.main() == 0
    result = json.loads(out.read_text())
    assert result["tickers"] == {}
    assert result["_meta"]["counts"]["total"] == 0
    assert "미수집 아님" not in result["_meta"]["coverage_note"]
    assert "수집 범위" in result["_meta"]["coverage_note"]


def test_index_shape_and_selfreport():
    if not IDX.exists():
        pytest.skip("색인 없음 — 빌더 미실행")
    d = json.loads(IDX.read_text(encoding="utf-8"))
    m = d["_meta"]
    assert "coverage_note" in m, "부재 의미(공시 없음 vs 미수집) 신고가 없다"
    assert "news" in m, "뉴스 미포함 사유 신고가 없다"
    assert m["counts"]["total"] == len(d["tickers"])
    for tk, v in list(d["tickers"].items())[:20]:
        assert v["m"] in ("KR", "US")
        assert 1 <= len(v["ev"]) <= m["max_per_ticker"]
        for e in v["ev"]:
            assert e["d"] >= m["cutoff"], "창 밖 항목이 실렸다"


def test_index_stays_browser_sized():
    """🚨 브라우저가 받는 파일이다. 원본 피드로 되돌리면 4MB 가 된다."""
    if not IDX.exists():
        pytest.skip("색인 없음")
    mb = IDX.stat().st_size / 1024 / 1024
    assert mb < 1.5, f"색인이 {mb:.2f}MB — 압축 상한(WINDOW_DAYS/MAX_PER_TICKER)이 풀렸다"


def test_publish_allowlist_registered():
    y = (ROOT / ".github" / "actions" / "publish-data" / "action.yml").read_text(encoding="utf-8")
    assert "nest_briefing_index.json" in y, "발행 목록 미등재 = 컴포넌트가 404 를 받는다"


def test_workflow_registered():
    w = (ROOT / ".github" / "workflows" / "daily_briefing.yml").read_text(encoding="utf-8")
    assert "nest_briefing_index_builder" in w, "빌더가 어느 워크플로에도 없다(RULE 4/8)"


# ── 브리핑 섹션 (2026-08-22) ────────────────────────────────
