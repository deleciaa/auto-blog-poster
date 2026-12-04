"""
멀티 플랫폼 & 한/영 듀얼 자동 포스팅 최종본

1. [it_news]     🌐 [오늘의 Tech Top 10] 전 세계 IT·테크 핵심 뉴스 + 실무 분석
2. [it_easy]     🌐 [테크 상식] 최신 테크 키워드를 쉽게 풀어쓴 해설
3. [family_trip] [주말 나들이] 7살 딸·5살 아들과 함께한 아빠의 실전 정복기

- Gemini 1회 호출로 한국어(KO) + 영어(EN) 동시 생성
- 429/503 시 지수 백오프 후 대체 모델 자동 전환
- 티스토리(TinyMCE 직접 주입), WordPress, Velog 발행
- 실제 사진 우선 이미지 수집: Wikimedia Commons → Pexels → Pixabay → Unsplash → (선택) DuckDuckGo → AI 이미지
- 발행 성공 시에만 기발행 이력 저장 (dry-run은 이력 미저장)
- 텔레그램 리포트 (줄 단위 분할로 HTML 태그 보호)
"""

import os
import re
import sys
import html
import json
import time
import random
import argparse
import logging
from datetime import datetime, timezone, timedelta
from urllib.parse import quote

import requests
import markdown
from google import genai
from google.genai import types

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import NoAlertPresentException

try:
    from ddgs import DDGS
except ImportError:
    try:
        from duckduckgo_search import DDGS
    except ImportError:
        DDGS = None


# ---------------------------------------------------------
# 0. 날짜(한국시간 기준) 및 환경 설정
# ---------------------------------------------------------
KST = timezone(timedelta(hours=9))
NOW_KST = datetime.now(KST)
TODAY_KO = f"{NOW_KST.month}월 {NOW_KST.day}일"
TODAY_EN = NOW_KST.strftime("%B %d, %Y")

LOG_DIR = os.path.abspath("./logs")
os.makedirs(LOG_DIR, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
for noisy in ("httpx", "google_genai", "urllib3"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
log = logging.getLogger("autopost")

env = os.environ.get
GEMINI_API_KEY = env("GEMINI_API_KEY")
GEMINI_MODELS = ["gemini-2.5-flash", "gemini-2.5-flash-lite"]

# 이미지 설정 (none | real | real_web)
IMAGE_SOURCE = (env("IMAGE_SOURCE", "real") or "real").lower()
UNSPLASH_ACCESS_KEY = env("UNSPLASH_ACCESS_KEY")
PEXELS_API_KEY = env("PEXELS_API_KEY")
PIXABAY_API_KEY = env("PIXABAY_API_KEY")

# 티스토리 설정
TISTORY_IT_BLOG_NAME = env("TISTORY_IT_BLOG_NAME") or "aaroneom"
TISTORY_FAMILY_BLOG_NAME = env("TISTORY_FAMILY_BLOG_NAME") or "lhimepapa"
TISTORY_COOKIES_JSON = env("TISTORY_COOKIES_JSON")

# WordPress 설정
WORDPRESS_URL = (env("WORDPRESS_URL") or "").rstrip("/")
WORDPRESS_USER = env("WORDPRESS_USER")
WORDPRESS_APP_PASS = env("WORDPRESS_APP_PASS")

# Velog 설정
VELOG_ACCESS_TOKEN = env("VELOG_ACCESS_TOKEN")
VELOG_REFRESH_TOKEN = env("VELOG_REFRESH_TOKEN")

# 텔레그램 설정
TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = env("TELEGRAM_CHAT_ID")

# 기발행 이력 파일
HISTORY_PATH = "posted_history.json"

client = genai.Client(
    api_key=GEMINI_API_KEY,
    http_options=types.HttpOptions(api_version="v1beta"),
) if GEMINI_API_KEY else None


# ---------------------------------------------------------
# 1. Gemini 호출기 (429/503 지수 백오프 + 모델 폴백)
# ---------------------------------------------------------
RETRYABLE_MARKERS = ("429", "503", "RESOURCE_EXHAUSTED", "UNAVAILABLE")


def call_gemini_smart(contents, use_search=True, temperature=0.7):
    tools = [types.Tool(google_search=types.GoogleSearch())] if use_search else None
    cfg = types.GenerateContentConfig(tools=tools, temperature=temperature)
    errors = []

    for model_name in GEMINI_MODELS:
        for attempt in range(3):
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=cfg,
                )
                if not getattr(resp, "text", None):
                    raise ValueError("빈 응답 반환")
                log.info("   🤖 Gemini 응답 성공 (모델: %s, temp: %.2f)", model_name, temperature)
                return resp
            except Exception as e:
                msg = str(e)
                errors.append(f"{model_name} #{attempt + 1} -> {msg[:300]}")
                log.warning("   ⚠️ [Gemini Warning] %s #%d: %s", model_name, attempt + 1, msg[:200])
                if any(m in msg for m in RETRYABLE_MARKERS):
                    time.sleep(4 * (2 ** attempt))  # 4초, 8초, 16초
                    continue
                time.sleep(3)
                break  # 재시도 무의미한 오류: 다음 모델로

    raise RuntimeError("Gemini 원고 생성 실패:\n" + "\n".join(errors))


def strip_non_bmp(text):
    return "".join(ch for ch in text if ord(ch) <= 0xFFFF)


# ---------------------------------------------------------
# 2. 이미지 수집 (실제 사진 우선 → AI 이미지 폴백)
# ---------------------------------------------------------
_used_images = set()


def _is_image_reachable(url):
    try:
        r = requests.get(
            url, stream=True, timeout=30,
            headers={"User-Agent": "Mozilla/5.0", "Range": "bytes=0-1023"},
        )
        ok = r.status_code < 400 and "image" in r.headers.get("Content-Type", "")
        r.close()
        return ok
    except requests.RequestException:
        return False


def get_free_ai_image(en_prompt):
    seed = random.randint(1000, 999999)
    full_prompt = f"{en_prompt}, editorial illustration, clean modern style, high quality, no text, no watermark"
    url = (
        f"https://image.pollinations.ai/prompt/{quote(full_prompt)}"
        f"?width=1200&height=675&model=flux&seed={seed}&nologo=true"
    )
    log.info("   🎨 무료 AI 이미지 생성: '%s'", en_prompt)
    time.sleep(3)
    if _is_image_reachable(url):
        return url, "AI Illustration (Pollinations.ai)"
    raise RuntimeError("Pollinations 응답 지연")


def _search_wikimedia(q):
    try:
        r = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            headers={"User-Agent": "auto-blog-poster/1.0"},
            timeout=12,
            params={
                "action": "query", "generator": "search", "gsrnamespace": 6,
                "gsrsearch": f"{q} filetype:bitmap", "gsrlimit": 8,
                "prop": "imageinfo", "iiprop": "url|extmetadata|mime",
                "iiurlwidth": 1200, "format": "json", "origin": "*",
            },
        )
        r.raise_for_status()
        pages = (r.json().get("query") or {}).get("pages", {})
        words = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", q) if len(w) > 2]
        for p in sorted(pages.values(), key=lambda x: x.get("index", 0)):
            ii = (p.get("imageinfo") or [{}])[0]
            if ii.get("mime") not in ("image/jpeg", "image/png"):
                continue
            lic = ii.get("extmetadata", {}).get("LicenseShortName", {}).get("value", "")
            if not (lic.upper().startswith("CC") or "public domain" in lic.lower()):
                continue
            url = ii.get("thumburl") or ii.get("url")
            title_clean = p.get("title", "").lower()
            if url and url not in _used_images and any(w in title_clean for w in words):
                _used_images.add(url)
                return url, f"Wikimedia Commons ({lic})"
    except Exception as e:
        log.warning("   ⚠️ Wikimedia 검색 실패: %s", e)
    return None


def _search_pexels(q):
    if not PEXELS_API_KEY:
        return None
    try:
        r = requests.get(
            "https://api.pexels.com/v1/search",
            headers={"Authorization": PEXELS_API_KEY},
            params={"query": q, "per_page": 10, "orientation": "landscape"},
            timeout=10,
        )
        r.raise_for_status()
        for p in r.json().get("photos", []):
            url = (p.get("src") or {}).get("large")
            if url and url not in _used_images:
                _used_images.add(url)
                return url, f"Photo by {p.get('photographer', 'Creator')} on Pexels"
    except Exception as e:
        log.warning("   ⚠️ Pexels 검색 실패: %s", e)
    return None


def _search_pixabay(q):
    if not PIXABAY_API_KEY:
        return None
    try:
        r = requests.get(
            "https://pixabay.com/api/",
            params={
                "key": PIXABAY_API_KEY, "q": q, "image_type": "photo",
                "orientation": "horizontal", "per_page": 10, "safesearch": "true",
            },
            timeout=10,
        )
        r.raise_for_status()
        for h in r.json().get("hits", []):
            url = h.get("largeImageURL") or h.get("webformatURL")
            if url and url not in _used_images:
                _used_images.add(url)
                return url, f"Photo by {h.get('user', 'Creator')} on Pixabay"
    except Exception as e:
        log.warning("   ⚠️ Pixabay 검색 실패: %s", e)
    return None


def _search_unsplash(q):
    if not UNSPLASH_ACCESS_KEY:
        return None
    try:
        r = requests.get(
            "https://api.unsplash.com/search/photos",
            headers={"Authorization": f"Client-ID {UNSPLASH_ACCESS_KEY}", "Accept-Version": "v1"},
            params={"query": q, "per_page": 5, "orientation": "landscape"},
            timeout=10,
        )
        r.raise_for_status()
        for p in r.json().get("results", []):
            url = p.get("urls", {}).get("regular")
            if url and url not in _used_images:
                _used_images.add(url)
                return url, f"Photo by {p.get('user', {}).get('name', 'Creator')} on Unsplash"
    except Exception as e:
        log.warning("   ⚠️ Unsplash 검색 실패: %s", e)
    return None


def _search_duckduckgo(q):
    if not DDGS:
        return None
    try:
        search_query = q if len(q.split()) > 1 else f"Korea {q}"
        log.info("   🔍 DuckDuckGo 사진 검색: '%s'", search_query)
        with DDGS() as ddgs:
            for r in list(ddgs.images(search_query, max_results=8)):
                url = r.get("image")
                if url and url not in _used_images and _is_image_reachable(url):
                    _used_images.add(url)
                    return url, f"Web Photo via DuckDuckGo ({q})"
    except Exception as e:
        log.warning("   ⚠️ DuckDuckGo 검색 실패: %s", e)
    return None


def get_image(en_keyword):
    if IMAGE_SOURCE == "none":
        return None

    fetchers = [_search_wikimedia, _search_pexels, _search_pixabay, _search_unsplash]
    if IMAGE_SOURCE == "real_web":
        fetchers.append(_search_duckduckgo)

    for fn in fetchers:
        try:
            res = fn(en_keyword)
            if res:
                return res
        except Exception:
            pass

    try:
        return get_free_ai_image(en_keyword)
    except Exception as e:
        log.warning("   ⚠️ 모든 이미지 소스 실패: %s", e)
        return None


# ---------------------------------------------------------
# 3. 기발행 이력 & 나들이 테마 로테이션
# ---------------------------------------------------------
def load_posted_history():
    default = {k: [] for k in ("it_news", "it_easy", "family_trip")}
    if os.path.exists(HISTORY_PATH):
        try:
            with open(HISTORY_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k in default:
                    data.setdefault(k, [])
                return data
        except Exception as e:
            log.warning("   ⚠️ 기발행 이력 로드 실패 (초기화): %s", e)
    return default


def save_posted_history(history):
    try:
        with open(HISTORY_PATH, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log.warning("   ⚠️ 기발행 이력 저장 실패: %s", e)


def record_published(category_key, title):
    """발행 성공 시에만 호출되어 이력을 저장합니다."""
    history = load_posted_history()
    history.setdefault(category_key, []).append(title)
    history[category_key] = history[category_key][-50:]
    save_posted_history(history)


TRIP_THEMES = [
    "서울 도심 속 숨은 박물관, 미술관 또는 역사 유적지 체험",
    "경기도 남부(용인, 수원, 화성, 이천, 안성 등) 체험농장, 수목원 또는 테마파크",
    "경기도 북부(파주, 포천, 양주, 가평, 남양주 등) 자연 생태공원, 숲체험 또는 이색 전시관",
    "인천(송도, 영종도, 강화도 등) 바다·갯벌 체험, 해양박물관 또는 공원 나들이",
    "강원도/충청권(춘천, 원주, 천안, 아산, 태안 등) 당일치기 또는 1박 2일 가족 여행지",
    "아이들이 직접 몸으로 뛰고 직업·과학·안전 체험을 할 수 있는 실내 키즈 체험관",
    "계절에 맞는 전통문화 마을, 식물원, 동물 교감 체험장 또는 공방 원데이클래스",
]
TODAY_TRIP_THEME = TRIP_THEMES[NOW_KST.toordinal() % len(TRIP_THEMES)]


# ---------------------------------------------------------
# 4. 공통 규칙 · 출력 형식 · 카테고리 프롬프트
# ---------------------------------------------------------
COMMON_RULES = """
[공통 작성 원칙]
- 독자는 IT 실무자와 주말 나들이를 준비하는 부모입니다. 과장 표현(충격, 대박, 역대급)은 쓰지 마세요.
- 수치·날짜·기업 발표·운영 정보는 검색으로 확인된 내용만 사용하고, 출처 매체나 발표 시점을 본문에 자연스럽게 밝히세요.
- 확인되지 않은 내용은 추측으로 채우지 말고 '~로 알려졌다', '~할 가능성이 크다'로 표현하세요.
- 영문본(EN)은 번역이 아니라 영어권 독자를 위해 처음부터 다시 쓴 글이어야 합니다.
- AI 번역투 금지. 문장은 짧고 명확하게, 한 문단은 3~4문장 이내로 쓰세요.
- 본문 중간에 [IMG: ...] 태그를 정확히 2개 넣고, 태그 위치는 해당 소제목 내용과 맞추세요.
"""

OUTPUT_FORMAT = """
[출력 형식 - 이 순서와 구분자를 반드시 지키세요]
===KO_START===
TITLE: 한국어 제목
(한국어 마크다운 본문)
TAGS: 한국어 태그 5개 (쉼표 구분)
===EN_START===
TITLE: English Title
(English markdown body)
TAGS: English tag 1, English tag 2, English tag 3, English tag 4, English tag 5
"""

POST_CATEGORIES = {
    "it_news": {
        "name": "1. 오늘의 Tech Top 10 & 실무 분석",
        "tistory_blog": TISTORY_IT_BLOG_NAME,
        "allow_velog": True,
        "use_search": True,
        "default_tags_ko": ["오늘의테크뉴스", "IT트렌드", "클라우드인프라", "AI반도체", "IT실무분석"],
        "default_tags_en": ["TechNews", "TechTop10", "CloudInfrastructure", "AIChips", "ITAnalysis"],
        "prompt": f"""
당신은 글로벌 클라우드·데이터센터·네트워크 인프라 현장을 14년 이상 운영해 온 IT 아키텍트이자 테크 애널리스트입니다.
Google 검색 도구로 {TODAY_KO}(2026년 기준) 전 세계와 국내 IT·테크 업계에서 실제로 보도된 뉴스 중, 독자에게 실질적 영향이 큰 핵심 10가지를 선정하세요.

[주제 선정 기준 - 우선순위]
1순위: AI 반도체·모델·데이터센터 투자 등 산업 판도를 바꾸는 발표
2순위: 클라우드 가격·장애, 보안 사고, 개인정보·AI 규제 등 실무와 직결된 이슈
3순위: 빅테크 실적·M&A·파트너십 중 시장 방향을 보여주는 뉴스
4순위: 국내 기업(삼성, SK, 네이버, 카카오, 통신사 등)의 의미 있는 기술 발표
- 단순 제품 출시 소식이나 광고성 기사는 제외하세요.
- 10개 주제가 서로 겹치지 않도록 고르세요.

[본문 구성]
1. 도입: 오늘 뉴스의 흐름을 한 문단으로 요약 (무엇이 달라지고 있는지)
2. ## 오늘의 핵심 요약: 3줄 불릿
3. ## Top 10 뉴스 분석: 번호 항목마다 아래 형식을 지키세요.
   **N. 뉴스 제목**
   - 무슨 일: 사실 2문장 (기업명, 수치, 시점 포함)
   - 왜 중요한가: 인프라·기업 IT 담당자 관점의 해석 1~2문장
   - 전문가 논평: 실무 경험에 기반한 한 줄 평가
4. ## 이슈 간 연결고리 분석: 여러 뉴스가 하나의 흐름으로 어떻게 이어지는지 설명하고, 아래 표를 1개 넣으세요.
   | 영역 | 현재 상황 | 향후 3~6개월 전망 | 실무 대응 포인트 |
5. ## 실무자를 위한 액션 아이템: 기업 IT팀·개발자·투자자 관점 체크리스트 3~4개
6. ## 마무리 체크포인트: 다음 주 주목할 변수 2가지

[톤] 확신 있는 전문가의 어조로 쓰되, "~라고 봅니다", "현장에서는 ~로 체감됩니다"처럼 관점을 드러내고 근거 없는 예측은 피하세요.
[IMG 태그 규칙] 본문에서 실제로 다룬 기업명·제품명·기술명을 영문으로 쓰세요. 예: [IMG: NVIDIA Blackwell GPU server rack]
[TAGS 규칙] 오늘의 핵심 키워드(인물, 기업, 기술명 등)를 한국어 5개, 영어 5개로 쓰세요.

{COMMON_RULES}

{OUTPUT_FORMAT}
"""
    },

    "it_easy": {
        "name": "2. 초보자·아이 눈높이 최신 테크 상식",
        "tistory_blog": TISTORY_IT_BLOG_NAME,
        "allow_velog": True,
        "use_search": True,
        "default_tags_ko": ["테크상식", "쉬운IT", "IT용어정리", "신기술트렌드", "초보자가이드"],
        "default_tags_en": ["TechExplained", "TechBasics", "EasyIT", "FutureTech", "TechGlossary"],
        "prompt": f"""
당신은 복잡한 AI·반도체·네트워크 기술을 초등학생도 이해할 수 있도록 풀어 쓰는 IT 교육 전문가이자 현업 엔지니어입니다. 비유는 정확해야 하고, 원리를 생략해 과장하지 마세요.
Google 검색으로 {TODAY_KO}(2026년 기준) 최근 테크 업계와 과학계에서 주목받는 기술 키워드 1가지를 고르세요.

[선정 기준]
- 뉴스에 자주 등장하지만 정확히 설명한 글이 드문 기술
- 스마트폰, 결제, 자동차, 의료, 게임, 가전 등 일상과 연결되는 기술
- 예시: 온디바이스 AI, HBM 메모리, 유리기판, 양자 내성 암호, 위성 인터넷, 에이전틱 AI

[본문 구성]
1. 도입: 일상의 장면 하나로 시작 (질문형 훅 1개)
2. ## 한 줄 정의: 초등학생도 이해할 문장 1개 + 전문 용어 정의 1개
3. ## 비유로 이해하기: 친숙한 사물에 빗댄 비유 1개와 비유의 한계 한 줄
4. ## 작동 원리 3단계: 1단계 / 2단계 / 3단계 (각 2문장)
5. ## 우리 생활에서 만나는 순간: 실제 제품·서비스 예시 2~3개
6. ## 장점과 한계: 아래 표 형식으로 3~4행
   | 구분 | 장점 | 한계 |
7. ## 전문가가 보는 전망: 업계 흐름과 향후 3년 관점 (근거 있는 방향성만)
8. ## 마무리 체크포인트: 핵심 3줄 요약 + 다음 글 예고 한 줄

[IMG 태그 규칙] 기술의 실제 시각 대상을 영문으로 쓰세요. 예: [IMG: HBM memory chip stacked layers]
[TAGS 규칙] 기술명과 검색 가능한 용어 위주로 한국어 5개, 영어 5개를 쓰세요.

{COMMON_RULES}

{OUTPUT_FORMAT}
"""
    },

    "family_trip": {
        "name": "3. 7살 딸·5살 아들 아빠의 주말 나들이 정복기",
        "tistory_blog": TISTORY_FAMILY_BLOG_NAME,
        "allow_velog": False,
        "use_search": True,
        "default_tags_ko": ["주말나들이", "아이와가볼만한곳", "가족여행", "남매육아", "주말코스추천"],
        "default_tags_en": ["KoreaFamilyTravel", "KidsActivitiesKorea", "WeekendTripKorea", "FamilyOuting", "TravelWithKids"],
        "prompt": f"""
당신은 7살 딸과 5살 아들을 키우는 아빠입니다. 아빠의 마음으로, 부모님들이 이 글만 보고 그대로 따라 나서도 문제없도록 실전 정보를 담아 나들이 글을 쓰세요.
화자 이름은 쓰지 말고 "첫째 딸", "둘째 아들", "저희 남매"로 지칭하세요.

[오늘의 필수 선정 테마]
- 반드시 '{TODAY_TRIP_THEME}' 테마에 해당하는 실제 장소를 1곳(많아도 2곳) 선정하세요.
- 과천국립과학관, 대형 프랜차이즈 아쿠아리움 등 뻔한 곳은 피하세요.
- 위치, 운영, 주차, 편의시설 정보는 검색으로 확인된 사실만 쓰세요.

[글의 목적과 작성 원칙]
- 아빠가 직접 다녀온 것처럼 쓰되, 부모가 그대로 따라 할 수 있는 정보를 담으세요.
- 요금·운영시간·휴무일은 바뀔 수 있으므로 "방문 전 공식 홈페이지에서 한 번 더 확인하세요"라는 안내를 자연스럽게 넣으세요.
- 아이 컨디션(낮잠, 배고픔, 유모차 이용)을 고려한 현실적인 동선을 쓰세요.

[본문 구성]
1. 도입: 아빠의 마음 한 문단 (왜 이곳을 골랐는지, 아이들이 어떤 표정을 지을지 기대하는 마음)
2. ## 한눈에 보는 나들이 요약: 표 형식 (항목 | 내용)
   장소, 위치, 추천 나이, 소요 시간, 주차, 예약 여부, 유모차 이용 가능 여부
3. ## 출발 전 준비물: 현장 기준 목록 (여벌 옷, 물티슈, 모자, 간식, 우비 등)
4. ## 가는 길: 자가용 기준과 대중교통 기준을 나눠 구체적으로
5. ## 시간대별 코스: 오전 / 점심 / 오후 순서. 각 단계마다 아이가 좋아할 포인트와 아빠의 한 줄 팁
6. ## 아빠의 현장 팁: 수유실·화장실 위치, 유모차 대여, 그늘 쉼터, 식사 방법 등 불릿 5개 이상
7. ## 예상 비용: 항목별 표 (입장료, 체험비, 식비, 주차비 등). 금액은 "약" 또는 "변동 가능"으로 표기
8. ## 아이들의 반응과 아빠의 솔직 후기: 좋았던 점과 아쉬운 점을 함께 쓰기
9. ## 이런 가족에게 추천 / 비추천: 목록 2개
10. ## 한눈에 정리 체크리스트: 출발 전 · 현장 · 귀가 후 3단계

[IMG 태그 규칙] 실제 장소명 영문 + Korea 조합으로 쓰세요. 예: [IMG: Paju Heyri Art Valley Korea]
[TAGS 규칙] 실제 장소명과 검색 키워드를 포함하세요.

{COMMON_RULES}

{OUTPUT_FORMAT}
"""
    },
}


# ---------------------------------------------------------
# 5. 파싱 & 원고 생성
# ---------------------------------------------------------
TITLE_RE = re.compile(r"^[#*\s]*TITLE\s*[:：]\s*(.+?)[*\s]*$", re.I)
TAGS_RE = re.compile(r"^[#*\s]*TAGS\s*[:：]\s*(.+?)[*\s]*$", re.I)


def parse_block(block_text):
    title = None
    tags = []
    body_lines = []

    for line in block_text.splitlines():
        s = line.strip()
        if title is None:
            m = TITLE_RE.match(s)
            if m:
                title = m.group(1).strip()
                continue
        m = TAGS_RE.match(s)
        if m:
            tags = [t.strip() for t in m.group(1).split(",") if t.strip()]
            continue
        body_lines.append(line)

    if not title:
        log.warning("   ⚠️ TITLE 줄을 찾지 못했습니다. 본문은 유지하고 카테고리명으로 대체합니다.")
        title = ""

    return title, "\n".join(body_lines).strip(), tags


def split_bilingual_raw(raw_text):
    """KO/EN 블록을 다중 방어 로직으로 분리"""
    cleaned = re.sub(r"^[#*\s]*===\s*KO_START\s*===[*\s]*", "", raw_text, flags=re.M | re.I).strip()

    # 1차: EN 구분자 (줄 시작 또는 문서 맨 앞 허용)
    en_split = re.split(
        r"(?:^|\n)[#*\s]*===\s*EN_START\s*===[*\s]*\n?",
        cleaned, maxsplit=1, flags=re.I,
    )
    if len(en_split) == 2:
        return en_split[0].strip(), en_split[1].strip()

    # 2차: 구분자 누락 시 두 번째 TITLE 기준 분리
    title_matches = list(re.finditer(r"^[#*\s]*TITLE\s*[:：]", cleaned, flags=re.M | re.I))
    if len(title_matches) >= 2:
        split_idx = title_matches[1].start()
        log.warning("   ⚠️ ===EN_START=== 누락 → 두 번째 TITLE 위치에서 자동 분리")
        return cleaned[:split_idx].strip(), cleaned[split_idx:].strip()

    log.warning("   ⚠️ 영문 블록 분리 실패: 단일 블록으로 처리됩니다.")
    return cleaned, ""


def generate_bilingual_posts(category_key):
    cat = POST_CATEGORIES[category_key]
    history = load_posted_history()
    past_items = history.get(category_key, [])

    exclude_instruction = ""
    if past_items:
        recent_list = " / ".join(past_items[-30:])
        exclude_instruction = f"""
[중복 금지 - 절대 제외 목록]
아래 제목/장소/주제는 이미 발행했으므로 절대 다시 선정하지 말고 완전히 새로운 대상을 고르세요:
- 기발행 목록: {recent_list}
"""

    prompt = f"""
{cat['prompt']}
{exclude_instruction}
[절대 금지 사항 및 출력 규칙]
- 반드시 `===KO_START===` 와 `===EN_START===` 구분자를 마크다운 기호나 공백 없이 단독 줄에 정확히 출력하세요.
- 한국어 글과 영어 글은 각각 독립된 완전한 게시글 형태로 작성하세요.
- 괄호형 메모 `(확인 필요)` 등 절대 출력 금지.
- AI 번역투("새로운 지평", "결론적으로", "In conclusion", "delve into") 금지.
- 가상의 화자 이름(김대현 등) 금지.
"""

    temp = 0.8 if category_key == "family_trip" else 0.6
    resp = call_gemini_smart(prompt, use_search=cat.get("use_search", True), temperature=temp)
    raw = (resp.text or "").strip()
    raw = re.sub(r"\([^)]*확인\s*필요[^)]*\)", "", raw)

    ko_part, en_part = split_bilingual_raw(raw)
    title_ko, md_ko_raw, tags_ko = parse_block(ko_part)
    title_en, md_en_raw, tags_en = parse_block(en_part) if en_part else ("", "", [])

    if not title_ko:
        title_ko = re.sub(r"^\d+\.\s*", "", cat["name"])
    if md_en_raw and not title_en:
        title_en = title_ko

    if not tags_ko:
        tags_ko = cat["default_tags_ko"]
    if not tags_en:
        tags_en = cat["default_tags_en"]

    img_tags_ko = re.findall(r"$$IMG:\s*(.+?)$$", md_ko_raw)
    img_tags_en = re.findall(r"$$IMG:\s*(.+?)$$", md_en_raw) if md_en_raw else []
    if img_tags_en and len(img_tags_en) != len(img_tags_ko):
        log.warning("   ⚠️ KO/EN 이미지 태그 개수 불일치 (KO %d / EN %d)", len(img_tags_ko), len(img_tags_en))

    resolved_imgs = []
    for kw in img_tags_ko[:2]:
        img = get_image(kw.strip())
        if img:
            url, credit = img
            resolved_imgs.append(f"\n\n![{kw.strip()}]({url})\n\n*Image: {credit}*\n\n")
        else:
            resolved_imgs.append("")

    def apply_images(md_text):
        idx = 0

        def _rep(_m):
            nonlocal idx
            val = resolved_imgs[idx] if idx < len(resolved_imgs) else ""
            idx += 1
            return val

        return re.sub(r"$$IMG:\s*(.+?)$$", _rep, md_text)

    md_ko = apply_images(md_ko_raw)
    md_en = apply_images(md_en_raw) if md_en_raw else ""
    return title_ko, md_ko, tags_ko, title_en, md_en, tags_en


def md_to_styled_html(md_text):
    html_body = markdown.markdown(md_text, extensions=["extra", "nl2br"])
    html_body = html_body.replace(
        "<img ",
        '<img style="max-width:100%;height:auto;border-radius:8px;margin:16px 0;display:block;" ',
    )
    html_body = html_body.replace(
        "<h2>",
        '<h2 style="margin-top:32px;margin-bottom:14px;font-size:1.35em;'
        'border-bottom:1px solid #e5e7eb;padding-bottom:6px;">',
    )
    return html_body


# ---------------------------------------------------------
# 6. 티스토리 웹 자동화
# ---------------------------------------------------------
def init_headless_driver():
    options = webdriver.ChromeOptions()
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1920,1080")
    options.add_argument(
        "--user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    )
    options.add_argument("--disable-blink-features=AutomationControlled")
    return webdriver.Chrome(options=options)


def inject_cookies_for_domain(driver, target_url):
    if not TISTORY_COOKIES_JSON:
        raise RuntimeError("TISTORY_COOKIES_JSON 시크릿 누락")
    try:
        cookies = json.loads(TISTORY_COOKIES_JSON)
    except Exception as e:
        raise RuntimeError(f"TISTORY_COOKIES_JSON JSON 파싱 실패: {e}")

    driver.get(target_url)
    time.sleep(2)

    if isinstance(cookies, dict):
        for name, value in cookies.items():
            try:
                driver.add_cookie({"name": name, "value": value, "path": "/"})
            except Exception:
                pass
    elif isinstance(cookies, list):
        for c in cookies:
            if not isinstance(c, dict):
                continue
            cookie_dict = {"name": c.get("name"), "value": c.get("value"), "path": c.get("path", "/")}
            if "domain" in c and "tistory.com" in c["domain"]:
                cookie_dict["domain"] = c["domain"]
            try:
                driver.add_cookie(cookie_dict)
            except Exception:
                pass


def post_to_tistory(driver, blog_name, title, html_body, tags):
    if not blog_name:
        raise RuntimeError("대상 티스토리 블로그 이름 누락")

    log.info("   🎯 대상 티스토리: https://%s.tistory.com", blog_name)
    inject_cookies_for_domain(driver, "https://www.tistory.com")
    inject_cookies_for_domain(driver, f"https://{blog_name}.tistory.com")

    driver.get(f"https://{blog_name}.tistory.com/manage/newpost/?type=post")
    time.sleep(3)

    try:
        driver.switch_to.alert.dismiss()
    except NoAlertPresentException:
        pass

    if any(m in driver.current_url for m in ["accounts.kakao.com", "/auth/login", "tistory.com/login"]):
        raise RuntimeError("티스토리 쿠키 만료. export_cookies.py로 갱신 필요.")

    title_inp = WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.CSS_SELECTOR, "#post-title-inp")))
    title_inp.clear()
    title_inp.send_keys(strip_non_bmp(title))
    time.sleep(0.5)

    safe_html = strip_non_bmp(html_body)

    injected = driver.execute_script(
        """
        if (window.tinymce && tinymce.activeEditor) {
            tinymce.activeEditor.setContent(arguments[0]);
            tinymce.activeEditor.fire('change');
            tinymce.activeEditor.save();
            return tinymce.activeEditor.getContent().length;
        }
        return -1;
        """,
        safe_html,
    )

    if injected and injected > 0:
        log.info("   📝 TinyMCE 본문 주입 성공: %d자", injected)
    else:
        WebDriverWait(driver, 10).until(EC.element_to_be_clickable((By.CSS_SELECTOR, "#editor-mode-layer-btn-open"))).click()
        time.sleep(0.5)
        WebDriverWait(driver, 10).until(EC.element_to_be_clickable((By.CSS_SELECTOR, "#editor-mode-html"))).click()
        time.sleep(1)
        try:
            driver.switch_to.alert.accept()
        except NoAlertPresentException:
            pass
        time.sleep(1)

        n = driver.execute_script(
            """
            var cmEl = document.querySelector('.CodeMirror');
            if (!cmEl || !cmEl.CodeMirror) return -1;
            cmEl.CodeMirror.setValue(arguments[0]);
            cmEl.CodeMirror.save();
            return cmEl.CodeMirror.getValue().length;
            """,
            safe_html,
        )
        log.info("   📝 HTML 코드 주입: %d자", n)
        time.sleep(0.5)

        WebDriverWait(driver, 10).until(EC.element_to_be_clickable((By.CSS_SELECTOR, "#editor-mode-layer-btn-open"))).click()
        time.sleep(0.5)
        driver.execute_script(
            """
            var el = document.querySelector('#editor-mode-wysiwyg')
                  || document.querySelector('#editor-mode-layer [id*="wysiwyg"]')
                  || document.querySelector('#editor-mode-layer li:first-child, #editor-mode-layer div[role="menuitem"]:first-child');
            if (el) el.click();
            """
        )
        time.sleep(1)
        try:
            driver.switch_to.alert.accept()
        except NoAlertPresentException:
            pass
        time.sleep(1)

    try:
        tag_inp = driver.find_element(By.CSS_SELECTOR, "#tagText")
        for t in tags[:5]:
            tag_inp.send_keys(strip_non_bmp(t))
            tag_inp.send_keys(Keys.ENTER)
            time.sleep(0.2)
    except Exception:
        pass

    WebDriverWait(driver, 10).until(EC.element_to_be_clickable((By.CSS_SELECTOR, "#publish-layer-btn"))).click()
    time.sleep(1)
    WebDriverWait(driver, 10).until(EC.element_to_be_clickable((By.CSS_SELECTOR, "#open20"))).click()
    time.sleep(0.5)
    WebDriverWait(driver, 10).until(EC.element_to_be_clickable((By.CSS_SELECTOR, "#publish-btn"))).click()

    WebDriverWait(driver, 20).until(lambda d: "newpost" not in d.current_url)
    return driver.current_url


# ---------------------------------------------------------
# 7. WordPress / Velog
# ---------------------------------------------------------
def post_to_wordpress(title, html_body):
    if not (WORDPRESS_URL and WORDPRESS_USER and WORDPRESS_APP_PASS):
        raise RuntimeError("WordPress 설정 누락")
    res = requests.post(
        f"{WORDPRESS_URL}/wp-json/wp/v2/posts",
        json={"title": title, "content": html_body, "status": "publish"},
        auth=(WORDPRESS_USER, WORDPRESS_APP_PASS),
        timeout=30,
    )
    if res.status_code != 201:
        raise RuntimeError(f"WordPress HTTP {res.status_code}: {res.text[:150]}")
    return res.json().get("link")


def post_to_velog(title, md_body, tags):
    if not VELOG_REFRESH_TOKEN:
        raise RuntimeError("VELOG_REFRESH_TOKEN 누락")

    url = "https://v2.velog.io/graphql"
    cookie = f"refresh_token={VELOG_REFRESH_TOKEN}"
    if VELOG_ACCESS_TOKEN:
        cookie = f"access_token={VELOG_ACCESS_TOKEN}; " + cookie
    headers = {
        "Cookie": cookie,
        "Content-Type": "application/json",
        "Origin": "https://velog.io",
        "Referer": "https://velog.io/",
    }

    r1 = requests.post(url, json={"query": "query { __typename }"}, headers=headers, timeout=20)
    new_access = r1.cookies.get_dict().get("access_token")
    if new_access:
        headers["Cookie"] = f"access_token={new_access}; refresh_token={VELOG_REFRESH_TOKEN}"

    query = """
    mutation WritePost($title: String, $body: String, $tags: [String], $is_markdown: Boolean,
                       $is_temp: Boolean, $is_private: Boolean, $url_slug: String, $meta: JSON!) {
        writePost(title: $title, body: $body, tags: $tags, is_markdown: $is_markdown,
                  is_temp: $is_temp, is_private: $is_private, url_slug: $url_slug, meta: $meta) {
            url_slug
            user { username }
        }
    }
    """
    slug = re.sub(r"[^0-9a-zA-Z가-힣]+", "-", title).strip("-")[:50] + f"-{int(time.time())}"
    variables = {
        "title": title, "body": md_body, "tags": tags[:5],
        "is_markdown": True, "is_temp": False, "is_private": False,
        "url_slug": slug, "meta": {},
    }
    res = requests.post(url, json={"query": query, "variables": variables}, headers=headers, timeout=30).json()
    post = (res.get("data") or {}).get("writePost")
    if not post:
        raise RuntimeError(f"Velog 발행 실패: {str(res)[:200]}")
    return f"https://velog.io/@{post['user']['username']}/{post['url_slug']}"


# ---------------------------------------------------------
# 8. 텔레그램 리포트
# ---------------------------------------------------------
def split_message(text, limit=3800):
    """줄 단위로 나눠 HTML 태그가 잘리지 않도록 합니다."""
    chunks, buf = [], ""
    for line in text.split("\n"):
        if len(buf) + len(line) + 1 > limit:
            if buf:
                chunks.append(buf)
            buf = line
        else:
            buf = f"{buf}\n{line}" if buf else line
    if buf:
        chunks.append(buf)
    return chunks


def send_telegram_report(results, target_count):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning("⚠️ 텔레그램 환경변수 누락으로 리포트 전송을 건너뜁니다.")
        return

    ok_items = [v for v in results.values() if v["status"] == "OK"]
    fail_items = [v for v in results.values() if v["status"] == "FAIL"]

    lines = [
        f"📊 <b>[{TODAY_KO}] 블로그 자동 발행 리포트</b>",
        f"✅ 성공: <b>{len(ok_items)}건</b> / ❌ 실패: <b>{len(fail_items)}건</b> (목표: {target_count}건)",
        "",
    ]

    platform_groups = {}
    for item in results.values():
        platform_groups.setdefault(item["platform"], []).append(item)

    for platform, items in platform_groups.items():
        ok_cnt = sum(1 for i in items if i["status"] == "OK")
        lines.append(f"<b>▸ {html.escape(platform)} ({ok_cnt}/{len(items)})</b>")
        for it in items:
            safe_title = html.escape(it["title"])
            if it["status"] == "OK":
                lines.append(f"  ✅ [{it['lang']}] <a href='{html.escape(it['info'])}'>{safe_title}</a>")
            else:
                safe_err = html.escape(str(it["info"])[:150])
                lines.append(f"  ❌ [{it['lang']}] {safe_title}")
                lines.append(f"     └ <i>사유: {safe_err}</i>")
        lines.append("")

    full_text = "\n".join(lines).strip()
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"

    for chunk in split_message(full_text):
        try:
            r = requests.post(
                url,
                json={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=15,
            )
            r.raise_for_status()
            log.info("📨 텔레그램 리포트 전송 완료")
        except Exception as e:
            log.error("🚨 텔레그램 리포트 전송 실패: %s", e)


# ---------------------------------------------------------
# 9. 메인 컨트롤러
# ---------------------------------------------------------
def expected_publish_count(categories, langs, targets):
    n = 0
    for k in categories:
        cat = POST_CATEGORIES[k]
        for _ in langs:
            if "tistory" in targets:
                n += 1
            if "wordpress" in targets:
                n += 1
            if "velog" in targets and cat["allow_velog"]:
                n += 1
    return n


def publish_one(fn, results, key, platform, lang, title, on_fail=None):
    try:
        url = fn()
        results[key] = {"platform": platform, "lang": lang, "title": title, "status": "OK", "info": url}
        log.info("✅ [%s][%s] 발행 완료: %s", platform, lang, url)
        return True
    except Exception as e:
        results[key] = {"platform": platform, "lang": lang, "title": title, "status": "FAIL", "info": str(e)}
        log.error("❌ [%s][%s] 실패: %s", platform, lang, e)
        if on_fail:
            try:
                on_fail()
            except Exception:
                pass
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--category", default="all", help="all | it_news | it_easy | family_trip")
    ap.add_argument("--platforms", default="all", help="all | tistory,wordpress,velog")
    ap.add_argument("--langs", default="ko,en", help="ko,en | ko | en")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not client:
        raise SystemExit("GEMINI_API_KEY 시크릿이 없습니다.")

    raw_platforms = [p.strip().lower() for p in args.platforms.split(",") if p.strip()]
    targets = ["tistory", "wordpress", "velog"] if "all" in raw_platforms else raw_platforms
    langs = [l.strip().lower() for l in args.langs.split(",") if l.strip()]
    categories = list(POST_CATEGORIES.keys()) if args.category == "all" else [args.category]

    driver = None
    if not args.dry_run and "tistory" in targets:
        driver = init_headless_driver()

    results = {}
    try:
        for cat_key in categories:
            if cat_key not in POST_CATEGORIES:
                continue
            cat = POST_CATEGORIES[cat_key]

            log.info("\n==================================================")
            log.info("✍️  [%s] 한/영 원고 생성 시작", cat["name"])
            if cat_key == "family_trip":
                log.info("🧭 오늘의 나들이 선정 테마: %s", TODAY_TRIP_THEME)

            try:
                title_ko, md_ko, tags_ko, title_en, md_en, tags_en = generate_bilingual_posts(cat_key)
            except Exception as e:
                log.error("🚨 [%s] 원고 생성 실패: %s", cat["name"], e)
                results[f"{cat_key}:gemini"] = {
                    "platform": "Gemini 원고 생성", "lang": "KO/EN", "title": cat["name"],
                    "status": "FAIL", "info": f"원고 생성 단계 실패: {e}",
                }
                continue

            log.info("📌 [KO] 제목: %s | 태그: %s", title_ko, ", ".join(tags_ko))
            if title_en:
                log.info("📌 [EN] Title: %s | Tags: %s", title_en, ", ".join(tags_en))

            posts = []
            if "ko" in langs and md_ko:
                posts.append(("KO", title_ko, md_ko, md_to_styled_html(md_ko), tags_ko))
            if "en" in langs and md_en:
                posts.append(("EN", title_en, md_en, md_to_styled_html(md_en), tags_en))

            if args.dry_run:
                for lang_code, title, md_body, _html, tags in posts:
                    print(f"\n=== [{cat_key} | {lang_code}] {title} ===\nTags: {tags}\n{md_body[:500]}...\n")
                continue

            any_ok = False
            for lang_code, title, md_body, html_body, tags in posts:
                if "tistory" in targets and driver:
                    blog = cat["tistory_blog"]
                    key = f"{cat_key}[{lang_code}]:tistory({blog})"
                    shot = os.path.join(LOG_DIR, f"fail_tistory_{cat_key}_{lang_code}.png")
                    any_ok |= publish_one(
                        lambda: post_to_tistory(driver, blog, title, html_body, tags),
                        results, key, f"티스토리 ({blog})", lang_code, title,
                        on_fail=lambda: driver.save_screenshot(shot),
                    )

                if "wordpress" in targets and WORDPRESS_URL:
                    any_ok |= publish_one(
                        lambda: post_to_wordpress(title, html_body),
                        results, f"{cat_key}[{lang_code}]:wordpress", "WordPress", lang_code, title,
                    )

                if "velog" in targets and cat["allow_velog"] and VELOG_REFRESH_TOKEN:
                    any_ok |= publish_one(
                        lambda: post_to_velog(title, md_body, tags),
                        results, f"{cat_key}[{lang_code}]:velog", "Velog", lang_code, title,
                    )

                time.sleep(6)

            # 발행이 한 건이라도 성공했을 때만 기발행 이력 저장
            if any_ok and title_ko:
                record_published(cat_key, title_ko)

    finally:
        if driver:
            driver.quit()

    if not args.dry_run:
        print("\n===== 최종 멀티 플랫폼 & 한/영 발행 요약 =====")
        for k, item in results.items():
            print(f"{'✅' if item['status'] == 'OK' else '❌'} {k:45s} -> {item['info']}")

        target_count = expected_publish_count(categories, langs, targets)
        send_telegram_report(results, target_count=target_count)

        if any(item["status"] == "FAIL" for item in results.values()):
            sys.exit(1)


if __name__ == "__main__":
    main()
