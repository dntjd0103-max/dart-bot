"""
공시 원문 LLM 분석 (dart-bot 업그레이드)

1) DART 공시 원문(XML)을 내려받아 '세부변동내역' 부분을 찾는다.
2) LLM(Gemini API)으로 변동일·보고사유·증감수량·단가를 구조화(JSON)해 추출한다.
3) 추출한 증감수량 합계를 DART API(elestock) 값과 대조해 검증한다.
4) 보고사유가 '장내매수'인 건만 의미 있는 매수로 보고,
   그 건에 한해 최근 뉴스를 붙여 LLM이 짧은 해석을 쓴다.
5) 추출 결과는 data/extractions.csv에 쌓는다.
"""

import csv
import io
import json
import os
import re
import time
import zipfile
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote

import requests

DART_API = "https://opendart.fss.or.kr/api"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
# 앞에서부터 차례로 시도한다. GEMINI_MODEL Secret을 넣으면 그 모델을 가장 먼저 쓴다.
DEFAULT_MODELS = ["gemini-3-flash-preview", "gemini-3.1-flash-lite"]
MAX_LLM_ALERTS = 15        # 하루 최대 분석 건수 (무료 한도 보호)
LLM_SLEEP = 5              # LLM 호출 간격(초)
TEXT_WINDOW = 6000         # LLM에 넘길 원문 길이
EXTRACT_LOG = Path(__file__).parent / "data" / "extractions.csv"

CATEGORIES = ["장내매수", "장내매도", "장외매수", "장외매도", "주식매수선택권행사",
              "증여", "상속", "유상증자", "무상증자", "신규선임", "신규보고", "기타"]


# ---------- 1. 공시 원문 ----------

def fetch_document_text(api_key, rcept_no):
    """공시 원문 zip → XML → 태그 제거한 텍스트."""
    resp = requests.get(f"{DART_API}/document.xml",
                        params={"crtfc_key": api_key, "rcept_no": rcept_no}, timeout=60)
    resp.raise_for_status()
    if not zipfile.is_zipfile(io.BytesIO(resp.content)):
        raise RuntimeError(f"원문을 받지 못함: {resp.content[:200]!r}")
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        raw = b"".join(zf.read(n) for n in zf.namelist() if n.lower().endswith(".xml"))
    for enc in ("utf-8", "cp949"):
        try:
            xml = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        xml = raw.decode("utf-8", errors="ignore")
    return html_to_text(xml)


def html_to_text(xml):
    xml = re.sub(r"<(TD|TE|TH|TU)[^>]*>", " | ", xml, flags=re.I)   # 표 칸 구분
    xml = re.sub(r"</?(TR|P|TABLE|TITLE)[^>]*>", "\n", xml, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", xml)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&")
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def cut_detail_section(text):
    """'세부변동내역' 표 주변만 잘라 LLM 비용을 줄인다."""
    idx = text.find("세부변동내역")
    if idx == -1:
        idx = text.find("변동내역")
    if idx == -1:
        return text[:TEXT_WINDOW]
    return text[max(0, idx - 300): idx + TEXT_WINDOW]


# ---------- 2. LLM 호출 ----------

def call_gemini(prompt, gemini_key, as_json=True):
    models = [m for m in [os.environ.get("GEMINI_MODEL")] if m] + DEFAULT_MODELS
    config = {"temperature": 0}
    if as_json:
        config["responseMimeType"] = "application/json"
    body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": config}
    last_error = None
    for model in models:
        for attempt in range(2):
            resp = requests.post(GEMINI_URL.format(model=model), json=body, timeout=90,
                                 headers={"x-goog-api-key": gemini_key})
            if resp.status_code == 429 and attempt == 0:   # 분당 한도 → 잠깐 쉬고 재시도
                time.sleep(30)
                continue
            break
        if resp.status_code in (400, 403, 404, 429):        # 모델 없음/한도 초과 → 다음 모델
            last_error = f"{model}: {resp.status_code} {resp.text[:200]}"
            continue
        resp.raise_for_status()
        parts = resp.json()["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts).strip()
        return json.loads(clean_json(text)) if as_json else text
    raise RuntimeError(f"LLM 호출 실패 — {last_error}")


def clean_json(text):
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(json)?", "", text).rstrip("`").strip()
    return text


EXTRACT_PROMPT = """너는 한국 DART 공시에서 정보를 정확히 옮겨 적는 추출기다.
아래는 '임원ㆍ주요주주특정증권등소유상황보고서' 원문 일부다. 보고자는 "{reporter}"이다.
'세부변동내역' 표의 각 행을 아래 JSON 형식으로 추출하라.

규칙
- 원문에 있는 값만 옮긴다. 없으면 null. 추측 금지.
- change_shares는 증감 주식 수(정수). 감소는 음수.
- price는 취득/처분 단가(원, 정수). 없으면 null.
- reason_raw에는 원문의 보고사유를 그대로 적는다 (예: "장내매수(+)").
- category는 다음 중 하나: {categories}

출력 형식
{{"transactions": [{{"date": "YYYY-MM-DD", "reason_raw": "...", "category": "...",
"stock_type": "보통주 등", "change_shares": 0, "price": null}}]}}

원문:
{text}
"""

COMMENT_PROMPT = """너는 한국 주식 리서치 보조다. 아래 내부자 장내매수 공시와 최근 뉴스 제목을 보고,
이 매수가 어떤 맥락일 수 있는지 한국어 2~3문장으로 짧게 정리하라.

규칙
- 뉴스 제목에 근거한 사실만 말하고, 근거가 없으면 "뉴스상 특별한 맥락은 확인되지 않음"이라고 쓴다.
- 매수 규모(금액·지분율 변화)가 작으면 작다고 말한다.
- 매수/매도 추천이나 주가 전망은 쓰지 않는다.

공시: {corp} / {reporter} ({position}) / 장내매수 {shares:,}주, 평균 {price}원, 약 {amount} / 지분 {rate:+.2f}%p
신호: {signal}

최근 뉴스 제목:
{news}
"""


# ---------- 3. 검증 · 판정 ----------

def summarize(alert, transactions):
    """추출 결과를 판정·검증 정보로 정리해 alert에 붙인다."""
    common = [t for t in transactions if "보통" in (t.get("stock_type") or "보통")] or transactions
    net = sum(int(t.get("change_shares") or 0) for t in common)
    market_buys = [t for t in common if t.get("category") == "장내매수"]
    buy_shares = sum(int(t.get("change_shares") or 0) for t in market_buys)
    priced = [t for t in market_buys if t.get("price")]
    avg_price = (sum(int(t["change_shares"]) * int(t["price"]) for t in priced)
                 / sum(int(t["change_shares"]) for t in priced)) if priced else None

    categories = sorted({t.get("category") or "기타" for t in common})
    alert.update({
        "llm_categories": "/".join(categories),
        "llm_net_shares": net,
        "market_buy_shares": buy_shares,
        "avg_price": round(avg_price) if avg_price else None,
        "verified": net == alert["change_shares"],
        "meaningful": buy_shares > 0,
    })
    return alert


def fetch_news(corp_name, limit=5):
    """구글 뉴스 RSS에서 최근 기사 제목 (키 필요 없음)."""
    url = f"https://news.google.com/rss/search?q={quote(corp_name)}+when:30d&hl=ko&gl=KR&ceid=KR:ko"
    try:
        resp = requests.get(url, timeout=20)
        resp.raise_for_status()
        items = ET.fromstring(resp.content).findall(".//item")[:limit]
    except Exception as e:
        print(f"  뉴스 조회 실패({corp_name}): {e}")
        return []
    news = []
    for it in items:
        title = (it.findtext("title") or "").strip()
        try:
            day = parsedate_to_datetime(it.findtext("pubDate")).strftime("%m/%d")
        except Exception:
            day = ""
        news.append(f"{day} {title}".strip())
    return news


def won(amount):
    if amount >= 1e8:
        return f"{amount / 1e8:,.1f}억원"
    return f"{amount / 1e4:,.0f}만원"


# ---------- 4. 전체 흐름 ----------

def enrich_alerts(alerts, dart_key, gemini_key, signal_label=None):
    """임원·주요주주 매수 alert 목록에 원문 추출·검증·해석을 붙인다."""
    targets = alerts[:MAX_LLM_ALERTS]
    texts = {}
    for a in targets:
        try:
            if a["rcept_no"] not in texts:
                texts[a["rcept_no"]] = cut_detail_section(fetch_document_text(dart_key, a["rcept_no"]))
            data = call_gemini(EXTRACT_PROMPT.format(
                reporter=a["reporter"], categories=", ".join(CATEGORIES),
                text=texts[a["rcept_no"]]), gemini_key)
            summarize(a, data.get("transactions", []))
            a["transactions"] = data.get("transactions", [])
            print(f"  {a['corp_name']} {a['reporter']}: {a['llm_categories']} "
                  f"(검증 {'일치' if a['verified'] else '불일치'})")

            if a["meaningful"]:
                news = fetch_news(a["corp_name"])
                price = a["avg_price"]
                a["comment"] = call_gemini(COMMENT_PROMPT.format(
                    corp=a["corp_name"], reporter=a["reporter"], position=a["position"],
                    shares=a["market_buy_shares"], price=f"{price:,}" if price else "미상",
                    amount=won(price * a["market_buy_shares"]) if price else "금액 미상",
                    rate=a["change_rate"],
                    signal=signal_label(a) if signal_label else "",
                    news="\n".join(news) or "(최근 30일 뉴스 없음)"), gemini_key, as_json=False)
                time.sleep(LLM_SLEEP)
        except Exception as e:
            a["llm_error"] = str(e)[:200]
            print(f"  {a['corp_name']} 분석 실패: {e}")
        time.sleep(LLM_SLEEP)
    save_extractions(targets)
    return alerts


def save_extractions(alerts):
    """LLM 추출 결과를 거래 행 단위로 기록 (나중에 검증·분석용)."""
    rows = []
    for a in alerts:
        for t in a.get("transactions", []):
            rows.append({
                "rcept_no": a["rcept_no"], "corp_name": a["corp_name"], "reporter": a["reporter"],
                "position": a["position"], "date": t.get("date"), "reason_raw": t.get("reason_raw"),
                "category": t.get("category"), "stock_type": t.get("stock_type"),
                "change_shares": t.get("change_shares"), "price": t.get("price"),
                "api_net_shares": a["change_shares"], "verified": a.get("verified"),
            })
    if not rows:
        return
    EXTRACT_LOG.parent.mkdir(exist_ok=True)
    new_file = not EXTRACT_LOG.exists()
    with EXTRACT_LOG.open("a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        if new_file:
            writer.writeheader()
        writer.writerows(rows)
