import os
import json
import logging
from flask import Flask, jsonify, render_template, request
from dotenv import load_dotenv
from collector import collect_stock_data, validate_stock_code
from dify_client import ask_dify_chatbot
from quant_engine import (
    calculate_rebalancing_portfolio,
    calculate_technical_indicators,
    fetch_naver_chart_with_indicators,
)
from dart_client import fetch_recent_disclosures, search_stock_catalog, resolve_stock_code
from coin_client import (
    search_coins,
    resolve_coin_market,
    fetch_coin_chart_with_indicators,
    collect_coin_data,
    fetch_crypto_heatmap,
)

# .env 환경변수 로드 (실행 경로와 무관하게 프로젝트 루트의 .env를 우선 로드)
_ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.exists(_ENV_PATH):
    load_dotenv(_ENV_PATH, override=True)
else:
    load_dotenv()

# 로깅 설정 (print 대신 logging 모듈 사용)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("StockAssistant")

app = Flask(__name__)


@app.after_request
def add_security_headers(response):
    """웹 보안 기본 헤더 적용 (MIME 스니핑·클릭재킹·리퍼러 유출 방지)."""
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response

@app.route("/")
def index():
    # 추후 Step 17에서 index.html을 작성하면 render_template('index.html')로 동작
    if os.path.exists(os.path.join(app.template_folder, "index.html")):
        return render_template("index.html")
    return jsonify({
        "status": "ready",
        "message": "Stock Data Collector & Briefing Tool backend is running."
    })

def _is_key_configured(env_name: str, placeholder_prefix: str = "your_") -> bool:
    val = os.getenv(env_name, "").strip()
    return bool(val and not val.startswith(placeholder_prefix))


def _build_stock_qa_fallback(stock_data: dict, question: str) -> str:
    """Dify·Gemini 호출 실패 시 실시간 수집된 종목 데이터를 바탕으로 후속 질문 정량 답변을 생성합니다."""
    name = stock_data.get("name") or stock_data.get("code") or "-"
    code = stock_data.get("code") or "-"
    snap = stock_data.get("snapshot") or {}
    tech = stock_data.get("technical") or {}
    fins = [f for f in (stock_data.get("financials") or []) if not f.get("is_consensus")]
    latest_fin = fins[-1] if fins else {}
    news = stock_data.get("news") or []
    etf = snap.get("etf_info") or {}
    is_us = stock_data.get("market_country") == "US"
    unit = "$" if is_us else "원"

    def _fmt_p(v):
        if v is None:
            return "-"
        return f"${v:,.2f}" if is_us else f"{int(round(v)):,}원"

    q_lower = (question or "").lower()
    lines = [
        f"### 📊 {name} ({code}) 실시간 데이터 기반 답변",
        f"- 외부 AI 모델이 일시 지연되어 실시간 수집된 팩트 데이터를 기준으로 핵심만 정리해 드립니다.",
        "",
    ]

    if any(k in q_lower for k in ("위험", "리스크", "손실", "망", "부채")):
        lines.append("### ⚠️ 리스크 및 재무 안정성 점검")
        if latest_fin:
            lines.append(f"- **부채비율 ({latest_fin.get('period', '-')})**: `{latest_fin.get('debt_ratio', '-')}%` (일반적으로 100% 미만이면 재무 안전, 200% 초과 시 주의)")
            lines.append(f"- **영업이익률 / ROE**: `{latest_fin.get('operating_margin', '-')}%` / `{latest_fin.get('roe', '-')}%`")
        if snap.get("position_52w") is not None:
            lines.append(f"- **52주 가격 위치**: `{snap.get('position_52w')}%` (52주 최저 {_fmt_p(snap.get('low52'))} ~ 최고 {_fmt_p(snap.get('high52'))})")
        if tech.get("rsi14") is not None:
            lines.append(f"- **기술적 과열/침체 여부**: RSI(14) `{tech.get('rsi14')}` (70 이상 과열, 30 이하 과매도)")
    elif any(k in q_lower for k in ("배당", "분배금", "주주")):
        lines.append("### 💰 배당 / 분배금 및 주주환원 지표")
        lines.append(f"- **배당수익률 (연)**: `{snap.get('dividend_yield', '-')}%`")
        if etf:
            lines.append(f"- **ETF 총보수**: 연 `{etf.get('total_fee', '-')}%` · 괴리율 `{etf.get('deviation_rate', '-')}%`")
        if snap.get("eps") is not None:
            lines.append(f"- **EPS (주당순이익)**: `{_fmt_p(snap.get('eps'))}` · **BPS**: `{_fmt_p(snap.get('bps'))}`")
    elif any(k in q_lower for k in ("뉴스", "호재", "악재", "이슈")):
        lines.append("### 📰 최신 뉴스 요약")
        if news:
            for n in news[:5]:
                lines.append(f"- **{n.get('title', '-')}** ({n.get('source', '뉴스')})")
        else:
            lines.append("- 최근 수집된 뉴스가 없습니다.")
    else:
        lines.append("### 📈 가격 위치 · 기술지표 · 밸류에이션 요약")
        lines.append(f"- **현재가**: `{_fmt_p(snap.get('current_price'))}` (등락률 `{snap.get('change_rate', '-')}%`, 52주 위치 `{snap.get('position_52w', '-')}%`)")
        lines.append(f"- **밸류에이션**: PER `{snap.get('per', '-')}배` · PBR `{snap.get('pbr', '-')}배` · 목표주가 `{_fmt_p(snap.get('target_price'))}`")
        lines.append(f"- **기술지표**: RSI(14) `{tech.get('rsi14', '-')}` · 20일선 `{_fmt_p(tech.get('ma20'))}` · 볼린저 위치 `{tech.get('bb_position_pct', '-')}%`")
        if news:
            lines.append(f"- **최신 뉴스**: {news[0].get('title', '-')}")

    return "\n".join(lines)


def _build_technical_qa_fallback(stock_name: str, code: str, latest: dict, question: str) -> str:
    """탭 3 지표해석기 Dify·Gemini 실패 시 계산된 기술지표 숫자 기반 초보자 해설을 생성합니다."""
    close = latest.get("close")
    ma5 = latest.get("ma5")
    ma20 = latest.get("ma20")
    ma60 = latest.get("ma60")
    bb_up = latest.get("bb_upper")
    bb_lo = latest.get("bb_lower")
    rsi = latest.get("rsi14")
    macd = latest.get("macd")
    macd_sig = latest.get("macd_signal")
    macd_hist = latest.get("macd_hist")

    rsi_msg = "데이터 없음"
    if rsi is not None:
        if rsi >= 70:
            rsi_msg = f"{rsi} — 단기 과매수(많이 오른) 구간으로 추격 매수 주의"
        elif rsi <= 30:
            rsi_msg = f"{rsi} — 단기 과매도(많이 빠진) 구간으로 기술적 반등 기대 구간"
        else:
            rsi_msg = f"{rsi} — 과열도 침체도 아닌 중립(30~70) 구간"

    trend_msg = "-"
    if close is not None and ma20 is not None:
        trend_msg = "20일선 위(단기 상승/회복 흐름)" if close >= ma20 else "20일선 아래(단기 조정/약세 흐름)"
        if ma60 is not None:
            trend_msg += " · " + ("정배열(20일선 > 60일선)" if ma20 >= ma60 else "역배열(20일선 < 60일선)")

    macd_msg = "-"
    if macd is not None and macd_sig is not None:
        macd_msg = "골든크로스/상승 모멘텀 (MACD > Signal)" if macd >= macd_sig else "데드크로스/조정 모멘텀 (MACD < Signal)"

    bb_msg = "-"
    if close is not None and bb_up is not None and bb_lo is not None and bb_up > bb_lo:
        pos = round(((close - bb_lo) / (bb_up - bb_lo)) * 100, 1)
        bb_msg = f"밴드 내 위치 {pos}% (하단 {bb_lo:,}원 ~ 상단 {bb_up:,}원)"

    return "\n".join([
        f"### 📊 {stock_name} ({code}) 기술지표 정량 해석",
        "- 외부 AI 모델이 일시 지연되어 Python이 직접 계산한 최신 지표를 기준으로 핵심 해석을 제공합니다.",
        "",
        f"- **현재 종가 / 이동평균선**: `{close:,}원` (MA5 `{ma5}`, MA20 `{ma20}`, MA60 `{ma60}`) → {trend_msg}" if close is not None else f"- **이동평균선**: MA20 `{ma20}`, MA60 `{ma60}`",
        f"- **RSI (14일, 힘의 세기)**: `{rsi_msg}`",
        f"- **볼린저밴드 (가격 변동 범위)**: {bb_msg}",
        f"- **MACD (추세 방향)**: MACD `{macd}` / Signal `{macd_sig}` / Hist `{macd_hist}` → {macd_msg}",
        "",
        f"> 참고 질문: {question}",
    ])


def _build_coin_qa_fallback(coin_data: dict, question: str) -> str:
    """탭 4 코인 후속 질문 시 Dify·Gemini 실패를 대비한 실시간 데이터 기반 정량 답변을 생성합니다."""
    info = coin_data.get("coin_info") or {}
    name = info.get("korean_name") or info.get("symbol") or "-"
    mkt = info.get("usdt_symbol") or "-"
    sp = coin_data.get("spot") or {}
    ft = coin_data.get("futures") or {}
    fg = coin_data.get("fear_greed") or {}
    km = coin_data.get("kimchi") or {}
    lr = coin_data.get("liquidation_roadmap") or {}
    tech = coin_data.get("technical") or {}
    news = coin_data.get("news") or []

    q_lower = (question or "").lower()
    lines = [
        f"### 🪙 {name} ({mkt}) 실시간 데이터 기반 답변",
        "- 외부 AI 모델이 일시 지연되어 실시간 수집된 현물·선물·심리 데이터를 기준으로 정리해 드립니다.",
        "",
    ]

    if any(k in q_lower for k in ("김프", "공포", "탐욕", "심리")):
        lines.append("### 😨 공포·탐욕 지수 & 김치프리미엄 해석")
        lines.append(f"- **공포·탐욕 지수**: `{fg.get('value', '-')}점 ({fg.get('classification_kr', '-')})` — 25 이하 극단적 공포, 75 이상 극단적 탐욕")
        lines.append(f"- **김치프리미엄**: `{km.get('premium_pct', '-')}%` (업비트 `{km.get('upbit_krw_price', '-')}원` vs 해외 환산 `{km.get('binance_krw_equiv', '-')}원`)")
    elif any(k in q_lower for k in ("뉴스", "호재", "악재")):
        lines.append("### 📰 최신 코인 뉴스")
        for n in news[:5]:
            lines.append(f"- **{n.get('title', '-')}** ({n.get('source', '뉴스')})")
        if not news:
            lines.append("- 최근 수집된 코인 뉴스가 없습니다.")
    else:
        lines.append("### 📊 현물·선물·청산·기술지표 핵심 요약")
        lines.append(f"- **현물(Spot)**: `${sp.get('price', '-')}` (24h `{sp.get('change_pct', '-')}%`)")
        if ft.get("available"):
            lines.append(f"- **선물·펀딩비**: 펀딩비 `{ft.get('funding_rate_pct', '-')}%` ({ft.get('funding_bias', '-')}) · 미결제약정 `${ft.get('open_interest_usdt', '-')}`")
        if lr.get("available"):
            lines.append(f"- **청산 로드맵 진단**: {lr.get('squeeze_diagnosis', '-')}")
        lines.append(f"- **일봉 기술지표**: RSI(14) `{tech.get('rsi14', '-')}` · MA20 `${tech.get('ma20', '-')}` · 구간 위치 `{tech.get('range_position_pct', '-')}%`")
        lines.append(f"- **시장 심리**: 공포·탐욕 `{fg.get('value', '-')}점 ({fg.get('classification_kr', '-')})` · 김프 `{km.get('premium_pct', '-')}%`")

    return "\n".join(lines)


@app.route("/test")
def test_collector_page():
    """1차 데이터 수집 브리핑 테스트 화면 반환"""
    return render_template("test.html")


@app.route("/health", methods=["GET"])
def health():
    """서버 상태 및 API 키 설정 여부만 반환 (키 값 자체는 절대 노출 금지)"""
    has_serper_key = _is_key_configured("SERPER_API_KEY")
    has_gemini_key = _is_key_configured("GEMINI_API_KEY")
    has_dify_analysis = _is_key_configured("DIFY_ANALYSIS_API_KEY")
    has_dify_technical = _is_key_configured("DIFY_TECHNICAL_API_KEY")
    has_dart_key = _is_key_configured("DART_API_KEY")

    logger.info(
        "[REQUEST] GET /health (serper=%s, dify_analysis=%s, dify_technical=%s, dart=%s)",
        has_serper_key,
        has_dify_analysis,
        has_dify_technical,
        has_dart_key,
    )

    return jsonify({
        "status": "ok",
        "services": {
            "serper_api_configured": has_serper_key,
            "gemini_api_configured": has_gemini_key,
            "dify_analysis_configured": has_dify_analysis,
            "dify_technical_configured": has_dify_technical,
            "dart_api_configured": has_dart_key,
        }
    })


@app.route("/fetch", methods=["POST"])
def fetch_stock():
    """종목코드를 받아 네이버 증권 데이터와 Serper 뉴스를 통합 수집해 JSON으로 반환합니다."""
    payload = request.get_json(silent=True) or {}
    raw_code = payload.get("code", "")

    logger.info("[REQUEST] POST /fetch code=%s", raw_code)

    try:
        code = validate_stock_code(raw_code)
    except ValueError as e:
        logger.warning("[ERROR] 잘못된 종목코드 입력 (code=%s): %s", raw_code, e)
        return jsonify({"error": str(e)}), 400

    try:
        data = collect_stock_data(code)
        logger.info(
            "[RESPONSE] 수집 성공 / name=%s, financials=%d, news=%d, errors=%d",
            data.get("name"),
            len(data.get("financials", [])),
            len(data.get("news", [])),
            len(data.get("errors", [])),
        )
        return jsonify(data), 200
    except Exception as e:
        logger.error("[ERROR] 수집 실패: %s", e, exc_info=True)
        return jsonify({"error": "데이터 수집 중 서버 내부 오류가 발생했습니다."}), 500


@app.route("/api/search", methods=["GET"])
def search_stocks():
    """종목명 또는 코드 일부로 자동완성 후보 목록을 반환합니다."""
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"results": []}), 200
    try:
        results = search_stock_catalog(q, limit=10)
        return jsonify({"results": results}), 200
    except Exception as e:
        logger.error("[ERROR] /api/search 실패: %s", e)
        return jsonify({"results": []}), 200


@app.route("/api/chart/naver", methods=["POST"])
def naver_timeframe_chart():
    """네이버 증권 차트 API에서 분봉(1/5/10/30/60분)·일·주·월봉 OHLCV 및 지표를 반환합니다."""
    payload = request.get_json(silent=True) or {}
    raw_input = (payload.get("code") or "").strip()
    timeframe = (payload.get("timeframe") or "day").strip()
    code = resolve_stock_code(raw_input)

    logger.info("[REQUEST] POST /api/chart/naver code=%s, timeframe=%s", code, timeframe)

    try:
        validated = validate_stock_code(code)
        chart_data = fetch_naver_chart_with_indicators(validated, timeframe=timeframe)
        return jsonify(chart_data), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.error("[ERROR] /api/chart/naver 실패: %s", e, exc_info=True)
        return jsonify({"error": "차트 데이터를 불러오는 중 오류가 발생했습니다."}), 500


@app.route("/api/chat/analysis", methods=["POST"])
def chat_analysis():
    """[탭1] 종목코드 또는 종목명으로 수집기 실행 후 Dify 일반 챗봇 ①에 근거 JSON을 전달합니다."""
    payload = request.get_json(silent=True) or {}
    raw_input = (payload.get("code") or "").strip()
    raw_code = resolve_stock_code(raw_input)
    question = (payload.get("question") or "").strip()
    conversation_id = (payload.get("conversation_id") or "").strip()

    logger.info("[REQUEST] POST /api/chat/analysis input=%s -> code=%s (followup=%s)", raw_input, raw_code, bool(conversation_id))

    try:
        code = validate_stock_code(raw_code)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    try:
        # 이미 해당 종목으로 대화가 시작된 후속 질문인 경우: 재수집 없이 Dify 대화 맥락을 이어감
        if conversation_id and question:
            try:
                dify_res = ask_dify_chatbot(
                    bot_type="analysis",
                    query=question,
                    inputs={},
                    conversation_id=conversation_id,
                )
                logger.info("[RESPONSE] /api/chat/analysis 후속 질문 완료 (code=%s)", code)
                return jsonify({
                    "answer": dify_res["answer"],
                    "conversation_id": dify_res["conversation_id"],
                    "stock_data": None,
                }), 200
            except Exception as followup_err:
                logger.warning("[AI-FALLBACK] /api/chat/analysis 후속 질문 지연 (%s) - 실시간 데이터 기반 응답 전환", followup_err)
                # conversation_id가 만료되었거나 Dify가 일시 오류인 경우 아래 통합 수집 + Gemini/정량 폴백 경로로 진행
                conversation_id = ""

        # 최초 분석 또는 폴백 후속 질문: 실시간 데이터 + 기술지표 + 시장환경 통합 수집
        stock_data = collect_stock_data(code)
        if not stock_data.get("name"):
            err_msg = stock_data["errors"][0]["message"] if stock_data.get("errors") else "종목 기본 정보를 가져오지 못했습니다."
            return jsonify({"error": err_msg}), 400

        # 탭 1에서도 기술지표(RSI, MACD, 이동평균선, 볼린저밴드 위치%) 및 최근 120일 트레이딩뷰 캔들 데이터 계산
        tech_series = {}
        is_foreign = stock_data.get("market_country") == "US"
        try:
            tech_calc = calculate_technical_indicators(
                code, days=365, display_days=120, is_foreign=is_foreign, known_name=stock_data.get("name")
            )
            tech_latest = tech_calc.get("latest", {})
            tech_series = tech_calc.get("series", {})
            bb_up = tech_latest.get("bb_upper")
            bb_lo = tech_latest.get("bb_lower")
            close_p = tech_latest.get("close")
            if bb_up and bb_lo and close_p and bb_up > bb_lo:
                bb_pos = ((close_p - bb_lo) / (bb_up - bb_lo)) * 100.0
                tech_latest["bb_position_pct"] = round(max(0.0, min(100.0, bb_pos)), 1)
            stock_data["technical"] = tech_latest

            # 네이버 실시간 시세(현재가·시가·고가·저가·거래량)가 있으면 마지막 캔들에 실시간 반영
            snap = stock_data.get("snapshot") or {}
            ohlcv = tech_series.get("ohlcv") or []
            if ohlcv and snap.get("current_price"):
                last_candle = ohlcv[-1]
                last_candle["close"] = snap["current_price"]
                if snap.get("open_price"):
                    last_candle["open"] = snap["open_price"]
                if snap.get("high_price"):
                    last_candle["high"] = snap["high_price"]
                if snap.get("low_price"):
                    last_candle["low"] = snap["low_price"]
                if snap.get("volume"):
                    last_candle["volume"] = snap["volume"]
        except Exception as tech_err:
            logger.warning("[QUANT] 탭1 기술지표 보조 계산 실패 (무시하고 진행): %s", tech_err)
            stock_data["technical"] = {}

        # Open DART 최근 90일 주요 공시 조회 (일반 주식일 때)
        if stock_data.get("asset_type") != "etf":
            try:
                stock_data["disclosures"] = fetch_recent_disclosures(code, days=90, limit=8)
            except Exception as dart_err:
                logger.warning("[DART] 공시 조회 실패 (무시하고 진행): %s", dart_err)
                stock_data["disclosures"] = []
        else:
            stock_data["disclosures"] = []

        stock_json = json.dumps(stock_data, ensure_ascii=False)
        stock_data["tech_series"] = tech_series
        try:
            stock_data["tv_chart"] = fetch_naver_chart_with_indicators(
                code, timeframe="day", is_foreign=is_foreign
            )
        except Exception:
            stock_data["tv_chart"] = None
        stock_name = stock_data.get("name", "")
        asset_type = stock_data.get("asset_type", "stock")
        is_user_question = bool(question)

        if not question:
            if is_foreign:
                question = (
                    "당신은 주식을 잘 모르는 초보자에게도 친절하게 설명하는 글로벌/미국 주식 수석 애널리스트입니다. "
                    f"아래 실시간 수집 데이터(JSON)만을 근거로 미국 종목 {stock_name}({code})에 대한 종합 분석 리포트를 작성해 주세요. "
                    "(모든 주가·목표주가·EPS·BPS는 미국 달러 USD($) 기준입니다.)\n"
                    "어려운 금융 용어(PER, PBR, RSI, MACD, 볼린저밴드 등)가 나올 때마다 반드시 괄호 안에 초보자용 쉬운 비유를 붙여주세요.\n\n"
                    "다음 구조로 깔끔하게 작성해 주세요:\n"
                    "### 1. 📊 핵심 답변 요약\n"
                    "- 오늘 미국 종목의 가격 흐름, 52주 내 위치(position_52w%), 핵심 포인트를 3줄 이내로 명쾌하게 요약\n"
                    "### 2. 🌐 시장 환경 및 핵심 지표\n"
                    "- 원/달러 환율 및 시가총액(market_cap_display), 거래량, 52주 최고/최저 대비 현재 위치 설명\n"
                    "### 3. 📈 가격 추이 및 기술지표 분석\n"
                    "- technical 데이터(20일/60일 이동평균선, RSI14, MACD, 볼린저밴드 위치%)를 바탕으로 단기 과열/저가 구간 여부를 쉽게 설명\n"
                    "### 4. 📋 밸류에이션 분석 (지금 싼가 비싼가?)\n"
                    "- 현재 PER, PBR, EPS, BPS 및 월가 애널리스트 평균 목표주가(target_price, 달러) 대비 현재가의 상승 여력(%) 설명\n"
                    "### 5. 📰 최신 뉴스 모멘텀 및 이슈\n"
                    "- 제공된 뉴스 5건을 바탕으로 핵심 호재 및 리스크 정리\n"
                    "### 6. ⚖️ 매수 vs 매도 우위 판단 (직접 결론)\n"
                    "- 수집된 데이터를 종합해 현재 **[매수 우위 / 중립 / 매도(관망) 우위]** 중 어느 쪽이 유리한지 직접 결론을 내리고, 매수 우위 근거 vs 매도(리스크) 근거를 숫자로 대비해 제시해 주세요."
                )
            elif asset_type == "etf":
                question = (
                    "당신은 주식을 잘 모르는 초보자에게도 친절하게 설명하는 여의도 수석 ETF 애널리스트입니다. "
                    f"아래 실시간 수집 데이터(JSON)만을 근거로 {stock_name}({code}) ETF에 대한 종합 분석 리포트를 작성해 주세요.\n"
                    "어려운 금융 용어(NAV, 괴리율, 총보수, RSI, 볼린저밴드 등)가 나올 때마다 반드시 괄호 안에 초보자용 쉬운 비유를 붙여주세요.\n\n"
                    "다음 구조로 깔끔하게 작성해 주세요:\n"
                    "### 1. 📊 핵심 답변 요약\n"
                    "- 오늘 시장(코스피/코스닥) 분위기 속에서 이 ETF가 어떤 흐름인지, 기술적 위치와 함께 3줄 이내로 명쾌하게 요약\n"
                    "### 2. 🌐 시장 환경 및 핵심 지표·수급\n"
                    "- 시장(코스피·코스닥·원/달러 환율), 기초지수, 운용사, 순자산(NAV), 괴리율(정가 여부), 총보수, 분배금, 52주 가격 위치(position_52w%) 풀이\n"
                    "### 3. 📈 가격 추이 및 기술지표 분석\n"
                    "- technical 데이터(20일/60일 이동평균선, RSI14, MACD, 볼린저밴드 위치%)를 바탕으로 현재 단기 과열인지 과매도(저가 구간)인지 쉬운 말로 설명\n"
                    "### 4. 📊 기간별 수익률 및 최신 뉴스\n"
                    "- 최근 1개월·3개월·6개월·1년 수익률 비교 및 최신 뉴스 5건 기반 호재·주의점 정리\n"
                    "### 5. ⚖️ 매수 vs 매도 우위 판단 (직접 결론)\n"
                    "- 수집된 데이터를 종합해 현재 **[매수 우위 / 중립 / 매도(관망) 우위]** 중 어느 쪽이 유리한지 직접 결론을 내리고, 매수 우위 근거 vs 매도(리스크) 근거를 숫자로 대비해 제시해 주세요."
                )
            else:
                question = (
                    "당신은 주식을 잘 모르는 초보자에게도 친절하게 설명하는 여의도 수석 애널리스트입니다. "
                    f"아래 실시간 수집 데이터(JSON)만을 근거로 {stock_name}({code})에 대한 종합 분석 리포트를 작성해 주세요.\n"
                    "어려운 금융 용어(PER, PBR, ROE, RSI, MACD, 볼린저밴드 등)가 나올 때마다 반드시 괄호 안에 초보자용 쉬운 비유를 붙여주세요.\n\n"
                    "다음 구조로 깔끔하게 작성해 주세요:\n"
                    "### 1. 📊 핵심 답변 요약\n"
                    "- 오늘 시장 분위기 속에서 이 종목의 가격 위치, 수급, 밸류에이션 핵심을 3줄 이내로 명쾌하게 요약\n"
                    "### 2. 🌐 시장 환경 및 수급 동향\n"
                    "- 시장(코스피·코스닥·원/달러 환율) 현황과 최근 외국인·기관·개인 순매수 수급(investor_trend), 외인소진율 해석\n"
                    "### 3. 📈 기술지표 및 가격 위치 분석\n"
                    "- 52주 위치(position_52w%)와 technical 데이터(20일/60일 이동평균선, RSI14, MACD, 볼린저밴드 위치%)를 바탕으로 단기 흐름과 지지/저항 구간을 쉽게 설명\n"
                    "### 4. 📋 밸류에이션 분석 (지금 싼가 비싼가?)\n"
                    "- 현재 PER vs 추정 PER, PBR·BPS, 증권사 목표주가 대비 현재가의 상승 여력(%)을 초보자도 이해하기 쉽게 설명\n"
                    "### 5. 📊 재무 건전성 및 최신 공시·뉴스\n"
                    "- 최근 3~5년 매출·영업이익·ROE·부채비율·영업활동현금흐름 추이(is_consensus가 true면 '추정치(E)' 명시), Open DART 주요 공시(disclosures) 및 최신 뉴스 5건 핵심 호재·리스크 정리\n"
                    "### 6. ⚖️ 매수 vs 매도 우위 판단 (직접 결론)\n"
                    "- 수집된 데이터를 종합해 현재 **[매수 우위 / 중립 / 매도(관망) 우위]** 중 어느 쪽이 유리한지 직접 결론을 내리고, 매수 우위 근거 vs 매도(리스크) 근거를 숫자로 대비해 제시해 주세요."
                )

        enriched_query = (
            f"[종목 심층 분석 요청: {stock_name} ({code})]\n"
            f"반드시 아래 실시간 수집 데이터(JSON)에 포함된 팩트와 숫자만을 근거로 답변하세요.\n\n"
            f"--- 수집 데이터(JSON) ---\n{stock_json}\n\n"
            f"--- 요청 내용 ---\n{question}"
        )

        try:
            dify_res = ask_dify_chatbot(
                bot_type="analysis",
                query=enriched_query,
                inputs={"stock_data": stock_json, "stock_code": code, "stock_name": stock_name},
                conversation_id="",
            )
        except Exception as ai_err:
            logger.warning("[AI-FALLBACK] /api/chat/analysis AI 일시 지연 (%s) - 정량 요약 제공", ai_err)
            if is_user_question:
                dify_res = {
                    "conversation_id": "",
                    "answer": _build_stock_qa_fallback(stock_data, question),
                }
            else:
                snap = stock_data.get("snapshot") or {}
                tech = stock_data.get("technical") or {}
                dify_res = {
                    "conversation_id": "",
                    "answer": (
                        f"### ⚠️ AI 서술형 리포트 일시 지연 안내\n"
                        f"- 외부 AI 모델 트래픽 과부하 또는 API 키 미설정으로 서술형 리포트 생성이 생략되었습니다. 아래 실시간 수집 지표와 상단 차트는 정상 반영되었습니다.\n\n"
                        f"### 📊 {stock_name} ({code}) 실시간 정량 요약\n"
                        f"- **현재가**: {snap.get('current_price', '-')} (등락률 {snap.get('change_rate', '-')}%)\n"
                        f"- **52주 구간 위치**: {snap.get('position_52w', '-')}%\n"
                        f"- **기술지표**: RSI(14) `{tech.get('rsi14', '-')}` · MA20 `{tech.get('ma20', '-')}` · 볼린저 위치 `{tech.get('bb_position_pct', '-')}%`\n"
                        f"- 아래 후속 질문 버튼을 눌러 궁금한 항목별 실시간 데이터 분석을 확인하실 수 있습니다."
                    ),
                }

        logger.info("[RESPONSE] /api/chat/analysis 최초 애널리스트 분석 완료 (code=%s, name=%s)", code, stock_name)
        return jsonify({
            "answer": dify_res["answer"],
            "conversation_id": dify_res["conversation_id"],
            "stock_data": stock_data,
        }), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.error("[ERROR] /api/chat/analysis 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/rebalance", methods=["POST"])
def rebalance_portfolio():
    """[탭2] 종목코드 리스트를 받아 몬테카를로 리밸런싱 비중과 효율적 프론티어를 계산합니다. (Dify 미사용)"""
    payload = request.get_json(silent=True) or {}
    raw_codes = payload.get("codes", [])

    if isinstance(raw_codes, str):
        codes_list = [c.strip() for c in raw_codes.split(",") if c.strip()]
    elif isinstance(raw_codes, list):
        codes_list = [str(c).strip() for c in raw_codes if str(c).strip()]
    else:
        return jsonify({"error": "종목코드 목록 형식이 올바르지 않습니다."}), 400

    logger.info("[REQUEST] POST /api/rebalance codes=%s", codes_list)

    try:
        validated_codes = [validate_stock_code(resolve_stock_code(c)) for c in codes_list]
        result = calculate_rebalancing_portfolio(validated_codes)
        logger.info("[RESPONSE] /api/rebalance 완료 (assets=%d)", len(result.get("assets", [])))
        return jsonify(result), 200
    except ValueError as e:
        logger.warning("[ERROR] /api/rebalance 입력 오류: %s", e)
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.error("[ERROR] /api/rebalance 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/technical/chart", methods=["POST"])
def technical_chart():
    """[탭3] 종목코드를 받아 FDR 기반 주가 및 기술지표(MA, RSI, MACD, 볼린저밴드)를 계산해 반환합니다."""
    payload = request.get_json(silent=True) or {}
    raw_code = payload.get("code", "")

    logger.info("[REQUEST] POST /api/technical/chart code=%s", raw_code)

    try:
        code = validate_stock_code(raw_code)
        result = calculate_technical_indicators(code)
        logger.info("[RESPONSE] /api/technical/chart 완료 (code=%s, name=%s)", code, result.get("name"))
        return jsonify(result), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.error("[ERROR] /api/technical/chart 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/technical/chat", methods=["POST"])
def technical_chat():
    """[탭3] 계산된 기술지표 숫자를 눈에 안 보이게 Dify 일반 챗봇 ②(지표해석기)에 주입해 설명을 받습니다."""
    payload = request.get_json(silent=True) or {}
    raw_code = payload.get("code", "")
    question = (payload.get("question") or "").strip()
    conversation_id = (payload.get("conversation_id") or "").strip()
    latest = payload.get("latest")
    stock_name = (payload.get("name") or "").strip()

    logger.info("[REQUEST] POST /api/technical/chat code=%s", raw_code)

    try:
        code = validate_stock_code(raw_code)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    if not question:
        question = "현재 계산된 이동평균선, 볼린저밴드, RSI, MACD 숫자를 초보자가 이해하기 쉽게 해석해 주세요."

    try:
        if not latest or not isinstance(latest, dict):
            calc = calculate_technical_indicators(code)
            latest = calc["latest"]
            stock_name = stock_name or calc.get("name", code)

        indicators_json = json.dumps(latest, ensure_ascii=False)
        injected_query = (
            f"[기술지표 해석 요청: {stock_name or code} ({code})]\n"
            f"아래 Python이 직접 계산한 최신 기술지표 숫자만을 근거로 초보자에게 알기 쉽게 설명해 주세요.\n\n"
            f"--- 계산된 최신 기술지표 ---\n{indicators_json}\n\n"
            f"--- 사용자 질문 ---\n{question}"
        )

        try:
            dify_res = ask_dify_chatbot(
                bot_type="technical",
                query=injected_query,
                inputs={"indicators": indicators_json, "stock_code": code, "stock_name": stock_name or code},
                conversation_id=conversation_id,
            )
        except Exception as ai_err:
            logger.warning("[AI-FALLBACK] /api/technical/chat AI 일시 지연 (%s) - 정량 해석 제공", ai_err)
            dify_res = {
                "conversation_id": "",
                "answer": _build_technical_qa_fallback(stock_name or code, code, latest, question),
            }

        logger.info("[RESPONSE] /api/technical/chat 완료 (code=%s)", code)
        return jsonify({
            "answer": dify_res["answer"],
            "conversation_id": dify_res["conversation_id"],
        }), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.error("[ERROR] /api/technical/chat 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/coin/heatmap", methods=["GET"])
def coin_heatmap():
    """[탭4] 트레이딩뷰 스타일 크립토 히트맵 데이터(시가총액 크기 + 24h 등락률 색상)를 반환합니다."""
    try:
        limit = min(50, max(10, int(request.args.get("limit", 30))))
        items = fetch_crypto_heatmap(limit=limit, include_stables=False)
        return jsonify({"items": items}), 200
    except Exception as e:
        logger.error("[ERROR] /api/coin/heatmap 실패: %s", e)
        return jsonify({"items": [], "error": str(e)}), 200


@app.route("/api/coin/search", methods=["GET"])
def coin_search():
    """[탭4] 업비트 원화 마켓 코인 자동완성 후보를 반환합니다."""
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"results": []}), 200
    try:
        return jsonify({"results": search_coins(q, limit=10)}), 200
    except Exception as e:
        logger.error("[ERROR] /api/coin/search 실패: %s", e)
        return jsonify({"results": []}), 200


@app.route("/api/coin/chart", methods=["POST"])
def coin_timeframe_chart():
    """[탭4] 바이낸스 USDT 현물/선물 분봉/일/주/월봉 캔들 및 32종+ 기술지표를 반환합니다."""
    payload = request.get_json(silent=True) or {}
    raw_query = (payload.get("market") or "").strip()
    timeframe = (payload.get("timeframe") or "day").strip()
    market_type = (payload.get("market_type") or "spot").strip()

    try:
        info = resolve_coin_market(raw_query)
        chart_data = fetch_coin_chart_with_indicators(
            info["market"], timeframe=timeframe, market_type=market_type
        )
        return jsonify(chart_data), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.error("[ERROR] /api/coin/chart 실패: %s", e, exc_info=True)
        return jsonify({"error": "코인 차트 데이터를 불러오는 중 오류가 발생했습니다."}), 500


@app.route("/api/coin/analysis", methods=["POST"])
def coin_analysis():
    """[탭4] 바이낸스 USDT 현물/선물·펀딩비 코인 종합 데이터 수집 후 Dify 일반 챗봇 ①로 심층 리포트 및 후속 질문을 처리합니다."""
    payload = request.get_json(silent=True) or {}
    raw_query = (payload.get("market") or "").strip()
    question = (payload.get("question") or "").strip()
    conversation_id = (payload.get("conversation_id") or "").strip()

    logger.info("[REQUEST] POST /api/coin/analysis market=%s (followup=%s)", raw_query, bool(conversation_id))

    try:
        if conversation_id and question:
            try:
                dify_res = ask_dify_chatbot(
                    bot_type="analysis",
                    query=question,
                    inputs={},
                    conversation_id=conversation_id,
                )
                return jsonify({
                    "answer": dify_res["answer"],
                    "conversation_id": dify_res["conversation_id"],
                    "coin_data": None,
                }), 200
            except Exception as followup_err:
                logger.warning("[AI-FALLBACK] /api/coin/analysis 후속 질문 지연 (%s) - 실시간 데이터 기반 응답 전환", followup_err)
                conversation_id = ""

        coin_data = collect_coin_data(raw_query)
        tv_chart = coin_data.pop("tv_chart", None)
        coin_json = json.dumps(coin_data, ensure_ascii=False)
        coin_info = coin_data.get("coin_info") or {}
        coin_name = coin_info.get("korean_name") or coin_info.get("symbol") or raw_query
        market = coin_info.get("usdt_symbol") or raw_query
        is_user_question = bool(question)

        if not question:
            question = (
                "당신은 암호화폐 초보자에게도 친절하게 설명하는 가상자산 현물·선물 수석 애널리스트입니다. "
                f"아래 바이낸스 USDT 실시간 수집 데이터(JSON)만을 근거로 {coin_name}({market}) 코인에 대한 종합 분석 리포트를 작성해 주세요.\n"
                "어려운 용어(펀딩비, 미결제약정, 베이시스, 김치프리미엄, 공포탐욕지수, RSI 등)가 나올 때마다 반드시 괄호 안에 초보자용 쉬운 비유를 붙여주세요.\n\n"
                "다음 구조로 깔끔하게 작성해 주세요:\n"
                "### 1. 📊 핵심 답변 요약\n"
                "- 현재 USDT 현물 가격 흐름, 구간 위치(range_position_pct%), 시장 심리를 3줄 이내로 명쾌하게 요약\n"
                "### 2. 🏦 현물 vs ⚡ 선물 시장 & 펀딩비 분석\n"
                "- **현물(Spot)**: 현재가($), 24시간 등락률, 24시간 거래대금(USDT) 정리\n"
                "- **선물(Futures)**: 마크가격/인덱스가격, 베이시스(basis_pct%), **펀딩비(funding_rate_pct%, 연환산, 롱/숏 쏠림)**, **미결제약정(open_interest_usdt)**, 현물 대비 선물 거래대금 비율(fut_spot_vol_ratio배)을 초보자도 이해하기 쉽게 해설\n"
                "### 3. 🎯 롱/숏 청산 로드맵 (스퀴즈 위험 구간)\n"
                "- **롱/숏 비율**: 글로벌 계정(global_long_pct vs global_short_pct) 및 상위 트레이더 포지션(top_long_pct vs top_short_pct)\n"
                "- **청산 로드맵(liquidation_roadmap)**: 상방 숏 스퀴즈 예상 구간(short_squeeze_levels)과 하방 롱 청산 위험 구간(long_squeeze_levels)의 핵심 가격대($)와 규모(USDT)를 짚어주고, 어느 쪽 청산 압력이 더 큰지(squeeze_diagnosis) 설명\n"
                "### 4. 😨 시장 심리, 비트코인 도미넌스 및 김치프리미엄\n"
                "- 공포·탐욕 지수(fear_greed: 오늘·어제·지난주·지난달 변화), **비트코인 도미넌스(btc_dominance%)**와 자금 흐름(BTC 집중 vs 알트 순환매), 업비트 기준 김치프리미엄(kimchi.premium_pct%) 풀이\n"
                "### 5. 🇺🇸 미국 주요 경제지표 일정 및 거시 상관관계\n"
                "- **미국 발표 일정(us_macro.events)**: 이번 주 예정된 미국 핵심 지표(PCE·GDP·CPI·고용·FOMC 등) 일정(KST)과 예상치·이전치 정리\n"
                "- **상관관계(us_macro.correlation)**: 최근 30일 BTC와 나스닥(QQQ), 달러인덱스(DXY), 미 10년물 국채금리(^TNX) 실측 상관계수를 바탕으로 거시 변수 민감도 설명\n"
                "### 5. 📈 가격 추이 및 기술지표 분석\n"
                "- technical 데이터(20일/60일 이동평균선, RSI14, MACD, 볼린저밴드)를 바탕으로 단기 과매도/과열 여부를 쉽게 설명\n"
                "### 6. 📰 최신 코인 뉴스 모멘텀 및 이슈\n"
                "- 제공된 최신 뉴스 기반 호재·악재 정리\n"
                "### 7. ⚖️ 매수 vs 매도 우위 판단 (직접 결론)\n"
                "- 수집된 현물·선물·펀딩비·청산 로드맵·기술지표 데이터를 종합해 현재 **[매수 우위 / 중립 / 매도(관망) 우위]** 중 어느 쪽이 유리한지 직접 결론을 내리고, 매수 우위 근거 vs 매도(리스크) 근거를 숫자로 대비해 제시해 주세요."
            )

        enriched_query = (
            f"[코인 현물·선물 심층 분석 요청: {coin_name} ({market})]\n"
            f"반드시 아래 실시간 수집 데이터(JSON)에 포함된 팩트와 숫자만을 근거로 답변하세요.\n\n"
            f"--- 수집 데이터(JSON) ---\n{coin_json}\n\n"
            f"--- 요청 내용 ---\n{question}"
        )

        try:
            dify_res = ask_dify_chatbot(
                bot_type="analysis",
                query=enriched_query,
                inputs={"stock_data": coin_json, "stock_code": market, "stock_name": coin_name},
                conversation_id="",
            )
        except Exception as ai_err:
            logger.warning("[AI-FALLBACK] /api/coin/analysis AI 일시 지연 (%s) - 정량 요약 제공", ai_err)
            if is_user_question:
                dify_res = {
                    "conversation_id": "",
                    "answer": _build_coin_qa_fallback(coin_data, question),
                }
            else:
                sp = coin_data.get("spot") or {}
                ft = coin_data.get("futures") or {}
                fg = coin_data.get("fear_greed") or {}
                dm = coin_data.get("btc_dominance") or {}
                lr = coin_data.get("liquidation_roadmap") or {}
                dify_res = {
                    "conversation_id": "",
                    "answer": (
                        f"### ⚠️ AI 서술형 리포트 일시 지연 안내\n"
                        f"- 외부 AI 모델 트래픽 과부하 또는 API 키 미설정으로 서술형 리포트 생성이 생략되었습니다. 상단 차트·현물/선물·펀딩비·청산 로드맵·거시지표 패널은 실시간 정상 수집되었습니다.\n\n"
                        f"### 🪙 {coin_name} ({market}) 실시간 정량 요약\n"
                        f"- **현물(Spot)**: `${sp.get('price', '-')}` (`{sp.get('change_pct', '-')}%`)\n"
                        f"- **선물·펀딩비**: 펀딩비 `{ft.get('funding_rate_pct', '-')}%` · 미결제약정 `${ft.get('open_interest_usdt', '-')}`\n"
                        f"- **시장 심리·도미넌스**: 공포·탐욕 `{fg.get('value', '-')}점 ({fg.get('classification_kr', '-')})` · BTC 도미넌스 `{dm.get('btc_dominance', '-')}%`\n"
                        f"- **청산 로드맵 진단**: {lr.get('squeeze_diagnosis', '-')}\n"
                    ),
                }

        coin_data["tv_chart"] = tv_chart
        logger.info("[RESPONSE] /api/coin/analysis 완료 (market=%s)", market)
        return jsonify({
            "answer": dify_res["answer"],
            "conversation_id": dify_res["conversation_id"],
            "coin_data": coin_data,
        }), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.error("[ERROR] /api/coin/analysis 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", 5050))
    debug = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    logger.info("[START] Flask server starting on http://%s:%s (debug=%s)", host, port, debug)
    app.run(host=host, port=port, debug=debug, use_reloader=False)
