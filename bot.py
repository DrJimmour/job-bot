"""Job alerts bot: collects data/BI/ML vacancies and sends new ones to Telegram.

Runs on a schedule in GitHub Actions. Everything you may want to change is in
the SETTINGS block right below.
"""
import html
import json
import os
import re
import sys
import time
import urllib.robotparser
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# ============================ SETTINGS ============================

MIN_SALARY = 800_000        # KZT per month: if the top of the range is lower, skip
TARGET_SALARY = 1_000_000   # KZT per month: marked green
# "from 650 000" with no upper limit may still end up at 800K+. Such listings
# are kept (with a warning) if they start at this amount or higher.
OPEN_ENDED_MIN = 600_000

# Job titles you want (English and Russian).
WANTED = r"""
    data\s*(analyst|analytics|scien|engineer|architect|quality|platform|ops)
  | (analyst|analytics|аналитик\w*)\W+(of\s+)?data
  | analytics\s+engineer | (bi|dwh|etl|sql|power\s*bi|tableau|qlik)\b.{0,25}(develop|engineer|analy|архитект|разработ|аналит|инженер|специалист)
  | (develop|engineer|analy|разработ|аналит|инженер)\w*.{0,20}\b(bi|dwh|etl|power\s*bi|tableau|qlik)\b
  | machine\s+learning | \bml\b | \bmlops\b | deep\s+learning | \bnlp\b | \bllm\b | computer\s+vision
  | \bai\s+(engineer|develop|scien) | (business|product|marketing|growth|web|risk|crm|cvm|quantitative|decision)\s+(data\s+)?(analy|scien)
  | дата[\s-]*(аналит|инженер|сай|сат) | аналитик\w*\s+(бизнес[\s-]*)?данн | анализ\w*\s+данн
  | инженер\w*\s+(по\s+)?(данн|машин) | машинн\w+\s+обучен
  | (бизнес|продуктов\w+|маркетингов\w+|product|web|веб|bi|crm|cvm|риск)[\s-]*аналитик
"""
# A plain "Analyst / Аналитик" is accepted too, unless it is one of these kinds.
PLAIN_ANALYST = r"\banalyst\b|аналитик"
OTHER_ANALYSTS = r"""
    систем | system | financ | финанс | кредит | credit | secur | безопасн | \bsoc\b | \bиб\b
  | медицин | medical | clinical | support | поддержк | complian | комплаенс | fraud | фрод | \baml\b
  | legal | юрид | treasur | казнач | tax | налог | trad | трейд | crypto | 1[сc]\b | \bqa\b | тестиров
  | товарн | закуп | supply | логист | лаборат | payroll | budget | бюджет | invest | инвест | \bsap\b
"""
# Never send these, whatever else the title says.
NEVER = r"\bintern(ship)?\b|trainee|стаж[её]р|стажировк|практикант|преподават|teacher|ментор|\bmentor\b|data\s+entry|\bdirector\b|\bchief\b|директор"

SEARCH_WORDS = [            # used on LinkedIn and Himalayas
    "data analyst", "data scientist", "data engineer", "BI analyst",
    "machine learning engineer", "business analyst", "product analyst",
]
HH_SEARCHES = [             # HeadHunter query language: OR and quotes work
    'аналитик OR analyst',
    '"data scientist" OR "data science" OR "data engineer" OR "инженер данных" OR "analytics engineer"',
    'BI OR DWH OR ETL OR "machine learning" OR ML OR "AI engineer"',
]
HH_ALMATY, HH_KAZAKHSTAN = 160, 40

TELEGRAM_CHANNELS = {       # public channel: is it only about Kazakhstan?
    "ml_jobs_kz": True,
    "datajobs_kz": True,
    "it_jobs_kz": True,
    "workitkz": True,
    "opento_data": False,
}

COMPANY_PAGES = {           # any page that lists vacancies as links
    "Kaspi.kz": "https://job.kaspi.kz/",
    "Kolesa Group": "https://kolesa.group/career",
    "inDrive": "https://careers.indrive.com/",
    "Astana Hub": "https://astanahub.com/ru/vacancy/",
    # Mostly for people living in Russia; remove the # to switch on:
    # "Habr Career": "https://career.habr.com/vacancies/data_scientist/remote",
}

SOURCES_OFF = set()         # e.g. {"LinkedIn", "RemoteOK"}

# ========================= END OF SETTINGS =========================

STATE_FILE = "state.json"
TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
DRY_RUN = os.environ.get("DRY_RUN") == "1"
MANUAL = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
NOW = datetime.now(timezone.utc)

FLAGS = re.I | re.X
WANTED_RE = re.compile(WANTED, FLAGS)
PLAIN_RE = re.compile(PLAIN_ANALYST, re.I)
OTHER_RE = re.compile(OTHER_ANALYSTS, FLAGS)
NEVER_RE = re.compile(NEVER, re.I)
JUNIOR_RE = re.compile(r"\bjunior\b|\bjun\b|младш|джуниор", re.I)
SENIOR_RE = re.compile(r"middle|\bmid\b|senior|миддл|старш", re.I)

ALMATY_RE = re.compile(r"almaty|алмат", re.I)
REMOTE_RE = re.compile(r"remote|удал[её]нн|удал[её]нк|дистанц|work from home", re.I)
OTHER_CITY_RE = re.compile(
    r"астан[аеыу]\b|astana|нур-султан|шымкент|shymkent|караганд|karagand|атырау|atyrau|актау|aktau"
    r"|актобе|aktobe|ташкент|tashkent|бишкек|bishkek|москв|moscow|минск|minsk|cyprus|кипр", re.I)
WORLD_RE = re.compile(r"worldwide|anywhere|global|kazakh|central asia|\basia\b|\bcis\b", re.I)

session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "ru,en;q=0.8",
})


def get(url, **params):
    """GET with one retry and a polite pause."""
    for attempt in (1, 2):
        try:
            r = session.get(url, params=params or None, timeout=30)
            if r.status_code == 429 and attempt == 1:
                time.sleep(20)
                continue
            r.raise_for_status()
            time.sleep(0 if DRY_RUN else 2)
            return r
        except (requests.ConnectionError, requests.Timeout):
            if attempt == 2:
                raise
            time.sleep(5)


# ---------------------------- filters ----------------------------

def title_ok(title):
    t = title or ""
    if NEVER_RE.search(t):
        return False
    if JUNIOR_RE.search(t) and not SENIOR_RE.search(t):
        return False
    if WANTED_RE.search(t):
        return True
    return bool(PLAIN_RE.search(t)) and not OTHER_RE.search(t)


FALLBACK_KZT = {"KZT": 1, "USD": 500, "EUR": 570, "RUB": 6, "GBP": 660}
_rates = None


def rate(currency):
    """How many tenge in one unit of the currency."""
    global _rates
    cur = {"KZ": "KZT", "RUR": "RUB", "₸": "KZT", "$": "USD", "€": "EUR", "₽": "RUB"}.get(
        (currency or "KZT").upper(), (currency or "KZT").upper())
    if cur == "KZT":
        return 1
    if _rates is None:
        try:
            data = get("https://open.er-api.com/v6/latest/KZT").json()["rates"]
            _rates = {k: 1 / v for k, v in data.items() if v}
        except Exception:
            _rates = FALLBACK_KZT
    return _rates.get(cur)


def make_salary(low, high, currency, period="month", note=""):
    """Returns {'low','high' in KZT/month, 'text'} or None when not stated."""
    low, high = low or None, high or None
    k = rate(currency)
    if not (low or high) or not k:
        return None
    mult = {"month": 1, "year": 1 / 12, "hour": 168, "day": 21, "week": 4.33}.get(period, 1)
    lo = low * k * mult if low else None
    hi = high * k * mult if high else None

    def short(v):
        return f"{v / 1e6:.2f}".rstrip("0").rstrip(".") + "M" if v >= 1e6 else f"{round(v / 1000)}K"
    if lo and hi and round(lo) != round(hi):
        text = f"{short(lo)} – {short(hi)} ₸"
    elif lo and hi:
        text = f"{short(lo)} ₸"
    else:
        text = f"from {short(lo)} ₸" if lo else f"up to {short(hi)} ₸"
    if k != 1 or period != "month":
        text = "≈ " + text
    return {"low": lo, "high": hi, "text": text + (f" {note}" if note else "")}


def salary_ok(s):
    if not s:
        return True
    if s["high"]:
        return s["high"] >= MIN_SALARY
    return s["low"] >= OPEN_ENDED_MIN


NUM = r"(\d{1,3}(?:[ .,']\d{3})+|\d+(?:[.,]\d+)?)\s*(млн|тыс|[kк](?!\w)|m(?!\w))?\.?"
CUR = r"(₸|kzt|тг|тнг|тенге|tenge|\$|usd|€|eur|₽|руб\w*|rub|rur)"
RANGE = rf"{NUM}\s*(?:(?:-|–|—|\bдо\b|\bto\b)\s*{NUM})?"
SAL_AFTER = re.compile(rf"(от|from|до|up to)?\s*{RANGE}\s*{CUR}", re.I)
RANGE_CUR = RANGE.replace(r"\bto\b)\s*", r"\bto\b)\s*(?:\$|€|₽|₸)?\s*")   # "$2,000 - $3,000"
SAL_BEFORE = re.compile(rf"(от|from|до|up to)?\s*{CUR}\s*{RANGE_CUR}", re.I)
SAL_BARE = re.compile(rf"(от|from|до|up to)?\s*{RANGE}", re.I)
SAL_WORD = re.compile(r"\bзп\b|з/п|зарплат|заработн|оплат|оклад|вилка|доход|salary|compensation|💰|💵|💶", re.I)


def _num(raw, unit):
    if raw is None:
        return None
    if re.fullmatch(r"\d{1,3}(?:[ .,']\d{3})+", raw):
        value = float(re.sub(r"\D", "", raw))
    else:
        value = float(raw.replace(",", "."))
    unit = (unit or "").lower()
    return value * (1e6 if unit in ("млн", "m") else 1e3 if unit else 1)


def salary_from_text(text, assume_kzt=True):
    lines = [re.sub(r"[\u00a0\u202f\u2009]", " ", x) for x in (text or "").splitlines()]
    lines.sort(key=lambda x: 0 if SAL_WORD.search(x) else 1)   # stable: salary lines first
    for line in lines:
        found = []
        before = [(m[1], m[3], m[4], m[5], m[6], m[2]) for m in SAL_BEFORE.finditer(line)]
        after = [(m[1], m[2], m[3], m[4], m[5], m[6]) for m in SAL_AFTER.finditer(line)]
        found = before + after if re.search(r"[$€₸]\s*\d", line) else after + before
        if assume_kzt and not found and SAL_WORD.search(line):
            found = [(m[1], m[2], m[3], m[4], m[5], "KZT") for m in SAL_BARE.finditer(line)]
        for prefix, a, ua, b, ub, cur in found:
            low, high = _num(a, ua or (ub if b else None)), _num(b, ub)
            if high and low and low > high:
                low = _num(a, ua)
            if b is None and (prefix or "").lower() in ("до", "up to"):
                low, high = None, low
            elif b is None and (prefix or "").lower() not in ("от", "from"):
                high = low
            c = cur.lower()
            c = ("KZT" if c in ("₸", "kzt", "тг", "тнг", "тенге", "tenge") else "USD" if c in ("$", "usd")
                 else "EUR" if c in ("€", "eur") else "RUB")
            period = ("hour" if re.search(r"в час|/\s*час|per hour|/\s*h(ou)?r|hourly", line, re.I)
                      else "year" if re.search(r"в год|per year|per annum|/\s*y(ea)?r|annual", line, re.I)
                      else "month")
            note = "gross" if re.search(r"gross|до вычета", line, re.I) else \
                   "net" if re.search(r"\bnet\b|на руки|чист", line, re.I) else ""
            s = make_salary(low, high, c, period, note)
            # Ignore numbers that cannot be a monthly salary (revenue, bonuses, user counts).
            if s and 60_000 <= (s["high"] or s["low"]) <= 15_000_000:
                return s
    return None


def job(source, uid, title, company, url, place, salary=None, note=""):
    title = re.sub(r"</?[a-z][^>]*>", "", title or "")
    return dict(source=source, uid=f"{source}:{uid}", title=" ".join(title.split()),
                company=" ".join((company or "").split()), url=url, place=place,
                salary=salary, note=note)


# ---------------------------- sources ----------------------------
# Each source returns (jobs, how_many_listings_were_read).

def parse_hh_html(page, remote_search):
    m = re.search(r'<template[^>]*id="HH-Lux-InitialState"[^>]*>(.*?)</template>', page, re.S)
    if not m:
        raise ValueError("hh page layout changed or a captcha was shown")
    try:
        state = json.loads(m[1])
    except ValueError:
        state = json.loads(html.unescape(m[1]))
    vacancies = state["vacancySearchResult"]["vacancies"]
    out = []
    for v in vacancies:
        vid = v.get("vacancyId") or v.get("id")
        area = (v.get("area") or {}).get("name", "")
        formats = json.dumps([v.get("workFormats"), v.get("@workSchedule"), v.get("workSchedule")]).upper()
        is_remote = "REMOTE" in formats
        if ALMATY_RE.search(area):
            place = "Almaty" + (" / remote possible" if is_remote else "")
        elif is_remote:
            place = f"Remote ({area})" if area else "Remote"
        elif remote_search and formats == "[NULL, NULL, NULL]":
            place = f"Remote ({area})"
        else:
            continue
        comp = v.get("compensation") or {}
        sal = make_salary(comp.get("from"), comp.get("to"), comp.get("currencyCode"),
                          note="gross" if comp.get("gross") else "net")
        company = v.get("company") or {}
        exp = {"between1And3": "1–3 yrs", "between3And6": "3–6 yrs", "moreThan6": "6+ yrs",
               "noExperience": "no experience"}.get(v.get("workExperience"), "")
        out.append(job("HeadHunter", vid, v.get("name"), company.get("visibleName") or company.get("name"),
                       f"https://hh.kz/vacancy/{vid}", place, sal, exp))
    return out, len(vacancies)


def parse_hh_rss(xml, remote_search):
    out, items = [], ET.fromstring(xml).findall(".//item")
    for it in items:
        link = it.findtext("link") or it.findtext("guid") or ""
        text = BeautifulSoup(it.findtext("description") or "", "html.parser").get_text("\n")
        vid = re.search(r"/vacancy/(\d+)", link)
        if not vid:
            continue
        company = re.search(r"компани\w*:?\s*([^\n]+)", text, re.I)
        region = re.search(r"Регион:?\s*([^\n]+)", text, re.I)
        region = region[1].strip() if region else ""
        if ALMATY_RE.search(region):
            place = "Almaty"
        else:
            place = f"Remote ({region})" if remote_search else (region or "Almaty")
        out.append(job("HeadHunter", vid[1], it.findtext("title"), company[1] if company else "",
                       f"https://hh.kz/vacancy/{vid[1]}", place, salary_from_text(text)))
    return out, len(items)


def headhunter(days):
    jobs, read, last_error = [], 0, None
    period = 7 if days > 3 else 3
    use_rss = False
    for area, remote in ((HH_ALMATY, False), (HH_KAZAKHSTAN, True)):
        for text in HH_SEARCHES:
            for page in range(4):
                q = dict(text=text, area=area, search_field="name", search_period=period,
                         order_by="publication_time", items_on_page=50, page=page)
                if remote:
                    q["work_format"] = "REMOTE"
                try:
                    if use_rss:
                        got, n = parse_hh_rss(get("https://hh.kz/search/vacancy/rss", **q).content, remote)
                    else:
                        try:
                            got, n = parse_hh_html(get("https://hh.kz/search/vacancy", **q).text, remote)
                        except requests.HTTPError as e:
                            if page and e.response is not None and e.response.status_code == 404:
                                break           # past the last page
                            raise
                except Exception as e:
                    if use_rss:
                        last_error = e
                        break
                    use_rss = True              # website failed, switch to the RSS feed
                    try:
                        got, n = parse_hh_rss(get("https://hh.kz/search/vacancy/rss", **q).content, remote)
                    except Exception as e2:
                        last_error = e2
                        break
                jobs += got
                read += n
                if use_rss or n < 50:
                    break
    if not read and last_error:
        raise last_error
    return jobs, read


def parse_linkedin(page, remote):
    out, cards = [], BeautifulSoup(page, "html.parser").select("li")
    count = 0
    for li in cards:
        title = li.select_one(".base-search-card__title")
        link = li.select_one("a.base-card__full-link") or li.select_one("a[href*='/jobs/view/']")
        if not title or not link:
            continue
        count += 1
        company = li.select_one(".base-search-card__subtitle")
        loc = li.select_one(".job-search-card__location")
        loc = loc.get_text(" ", strip=True) if loc else ""
        jid = re.search(r"(\d{6,})(?:\?|$)", link["href"])
        if not jid:
            continue
        if ALMATY_RE.search(loc):
            place = "Almaty" + (" / remote" if remote else "")
        elif remote and re.search("kazakh|казах", loc, re.I):
            place = "Remote (Kazakhstan)"
        elif re.fullmatch(r"kazakhstan|казахстан", loc, re.I):
            place = "Kazakhstan (city not stated)"
        else:
            continue
        sal = li.select_one(".job-search-card__salary-info")
        out.append(job("LinkedIn", jid[1], title.get_text(), company.get_text() if company else "",
                       f"https://www.linkedin.com/jobs/view/{jid[1]}", place,
                       salary_from_text(sal.get_text(" "), False) if sal else None))
    return out, count


def linkedin(days):
    jobs, read, error, fails = [], 0, None, 0
    for remote in (False, True):
        for words in SEARCH_WORDS:
            q = dict(keywords=words, f_TPR=f"r{days * 86400}", start=0,
                     location="Kazakhstan" if remote else "Almaty, Kazakhstan")
            if remote:
                q["f_WT"] = 2
            try:
                got, n = parse_linkedin(get(
                    "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search", **q).text, remote)
                jobs += got
                read += n
            except Exception as e:
                error, fails = e, fails + 1
                if fails >= 3:          # being refused: stop asking
                    break
        if fails >= 3:
            break
    if error and not read:
        raise error
    return jobs, read


def parse_telegram(page, channel, kz_only, days):
    out, posts = [], BeautifulSoup(page, "html.parser").select(".tgme_widget_message[data-post]")
    for p in posts:
        body, when = p.select_one(".tgme_widget_message_text"), p.select_one("time[datetime]")
        if not body or not when:
            continue
        if NOW - datetime.fromisoformat(when["datetime"]) > timedelta(days=days):
            continue
        for br in body.find_all("br"):
            br.replace_with("\n")
        text = body.get_text()
        if re.search(r"#резюме|#resume|ищу работу", text, re.I):
            continue
        lines = [x.strip(" \t•-—*⚡🔥📌") for x in text.splitlines() if x.strip()]
        lines = [x for x in lines if not re.fullmatch(r"(#\S+[\s,]*)+", x)]
        idx = next((i for i, x in enumerate(lines[:8]) if len(x) < 140 and title_ok(x)), None)
        if idx is None or any(NEVER_RE.search(x) for x in lines[:idx + 1]):
            continue
        almaty, remote = ALMATY_RE.search(text), REMOTE_RE.search(text)
        if almaty:
            place = "Almaty" + (" / remote possible" if remote else "")
        elif remote:
            place = "Remote (check the country rules)" if not kz_only else "Remote"
        elif kz_only and not OTHER_CITY_RE.search(text):
            place = "location not stated"
        else:
            continue
        company = re.search(r"(?:компания|company|работодатель)\s*:\s*([^\n]+)", text, re.I)
        title = re.sub(r"^(должность|вакансия|позиция|position|title|vacancy)\s*:\s*", "", lines[idx], flags=re.I)
        if company:
            company = company[1]
        else:                           # many posts put the company on the next line
            nxt = lines[idx + 1] if idx + 1 < len(lines) else ""
            company = nxt if 0 < len(nxt) < 60 and not re.search(r"\d{3}|:|" + ALMATY_RE.pattern, nxt, re.I) else ""
        out.append(job(f"TG @{channel}", p["data-post"], title, company,
                       f"https://t.me/{p['data-post']}", place, salary_from_text(text, kz_only)))
    return out, len(posts)


def telegram_channels(days):
    jobs, read, broken = [], 0, []
    for ch, kz_only in TELEGRAM_CHANNELS.items():
        try:
            got, n = parse_telegram(get(f"https://t.me/s/{ch}").text, ch, kz_only, max(days, 4))
            jobs += got
            read += n
            if not n:
                broken.append(ch)
        except Exception:
            broken.append(ch)
    if not read:
        raise ValueError("no channel could be read")
    if broken:
        print("Telegram channels with no posts:", ", ".join(broken))
    return jobs, read


def yearly(low, high, currency, period=None):
    """Remote boards rarely say the period, so guess it from the size."""
    top = high or low
    if not top:
        return None
    p = (period or "").lower()
    if p.startswith(("year", "annual")):
        p = "year"
    elif p.startswith(("month", "hour", "week", "day")):
        p = re.match("month|hour|week|day", p)[0]
    else:
        usd = top * (rate(currency) or 0) / (rate("USD") or 1)
        p = "year" if usd >= 15000 else "hour" if usd < 300 else "month"
    return make_salary(low, high, currency, p)


def himalayas(days):
    jobs, read = [], 0
    for words in SEARCH_WORDS:
        data = get("https://himalayas.app/jobs/api/search", q=words, country="KZ", sort="recent").json()
        for j in data.get("jobs", []):
            read += 1
            where = [x.get("alpha2", "") if isinstance(x, dict) else str(x) for x in j.get("locationRestrictions") or []]
            if where and not any(x in ("KZ", "Kazakhstan") for x in where):
                continue
            ts = j.get("pubDate") or 0
            if isinstance(ts, (int, float)) and ts:
                ts = ts / 1000 if ts > 1e11 else ts
                if NOW.timestamp() - ts > (days + 2) * 86400:
                    continue
            url = j.get("applicationLink") or j.get("guid")
            jobs.append(job("Himalayas", j.get("guid") or url, j.get("title"), j.get("companyName"), url,
                            "Remote (Kazakhstan OK)" if where else "Remote (worldwide)",
                            yearly(j.get("minSalary"), j.get("maxSalary"), j.get("currency"))))
    return jobs, read


def recent(date_text, days):
    try:
        d = datetime.fromisoformat(str(date_text).replace("Z", "+00:00"))
        d = d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        return NOW - d <= timedelta(days=days + 2)
    except ValueError:
        return True


def jobicy(days):
    data = get("https://jobicy.com/api/v2/remote-jobs", count=100, industry="data-science").json().get("jobs", [])
    return [job("Jobicy", j.get("id"), html.unescape(j.get("jobTitle", "")), html.unescape(j.get("companyName", "")),
                j.get("url"), f"Remote ({j.get('jobGeo')})",
                yearly(j.get("salaryMin"), j.get("salaryMax"), j.get("salaryCurrency"), j.get("salaryPeriod")))
            for j in data if WORLD_RE.search(j.get("jobGeo") or "") and recent(j.get("pubDate"), days)], len(data)


def remotive(days):
    data = get("https://remotive.com/api/remote-jobs").json().get("jobs", [])
    return [job("Remotive", j.get("id"), j.get("title"), j.get("company_name"), j.get("url"),
                f"Remote ({j.get('candidate_required_location')})")
            for j in data if WORLD_RE.search(j.get("candidate_required_location") or "")
            and recent(j.get("publication_date"), days)], len(data)


def remoteok(days):
    data = [j for j in get("https://remoteok.com/api").json() if j.get("position")]
    return [job("RemoteOK", j.get("id"), html.unescape(j["position"]), html.unescape(j.get("company", "")), j.get("url"),
                f"Remote ({j.get('location') or 'check the country rules'})",
                yearly(j.get("salary_min"), j.get("salary_max"), "USD", "year"))
            for j in data if (not j.get("location") or WORLD_RE.search(j["location"]))
            and recent(j.get("date"), days)], len(data)


def parse_company(page, base, name):
    soup, out, links = BeautifulSoup(page, "html.parser"), {}, 0
    host = urlparse(base).netloc
    for a in soup.select("a[href]"):
        url = urljoin(base, a["href"]).split("#")[0]
        if urlparse(url).netloc != host or url.rstrip("/") == base.rstrip("/"):
            continue
        links += 1
        parts = [x for x in a.get_text("\n", strip=True).split("\n") if x]
        title = next((x for x in parts if len(x) < 140 and title_ok(x)), None)
        if not title or url in out:
            continue
        card, near = a, " ".join(parts)
        # Look at the surrounding card for the city, but not at neighbouring vacancies.
        while card.parent is not None and len(card.parent.select("a[href]")) <= 2:
            card = card.parent
            near = card.get_text(" ", strip=True)
        if ALMATY_RE.search(near):
            place = "Almaty"
        elif REMOTE_RE.search(near):
            place = "Remote"
        elif OTHER_CITY_RE.search(near):
            continue
        else:
            place = "location not stated"
        out[url] = job(name, url, title, name if name != "Astana Hub" else "", url, place, salary_from_text(near, False))
    return list(out.values()), links


def allowed_by_robots(url):
    p = urlparse(url)
    try:
        r = session.get(f"{p.scheme}://{p.netloc}/robots.txt", timeout=15)
    except requests.RequestException:
        return True
    if r.status_code != 200:
        return True
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(r.text.splitlines())
    return rp.can_fetch("*", url)


def company_source(name, url):
    def fetch(days):
        if not allowed_by_robots(url):
            raise ValueError("the site asks bots not to read this page")
        got, links = parse_company(get(url).text, url, name)
        if not links:
            raise ValueError("no links on the page (it probably needs a real browser)")
        return got, links
    return fetch


SOURCES = {
    "HeadHunter": headhunter, "LinkedIn": linkedin, "Telegram channels": telegram_channels,
    "Himalayas": himalayas, "Jobicy": jobicy, "Remotive": remotive, "RemoteOK": remoteok,
    **{n: company_source(n, u) for n, u in COMPANY_PAGES.items()},
}


# ---------------------------- Telegram ----------------------------

def tg(method, **payload):
    for _ in range(3):
        try:
            r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=payload, timeout=30)
            data = r.json()
        except (requests.RequestException, ValueError):
            time.sleep(5)               # never print the exception: its URL holds the token
            continue
        if data.get("ok"):
            return data["result"]
        if data.get("error_code") == 429:
            time.sleep(data.get("parameters", {}).get("retry_after", 5) + 1)
            continue
        sys.exit(f"Telegram refused {method}: {data.get('description')}")
    sys.exit(f"Telegram did not answer {method}")


def send(chat, text):
    if DRY_RUN:
        print(text, "\n" + "-" * 40)
        return
    tg("sendMessage", chat_id=chat, text=text, parse_mode="HTML", link_preview_options={"is_disabled": True})
    time.sleep(1.1)


def find_chat(state):
    if DRY_RUN:
        return 0
    if os.environ.get("TELEGRAM_CHAT_ID", "").strip():
        return os.environ["TELEGRAM_CHAT_ID"].strip()
    if not state.get("chat_id"):
        for u in tg("getUpdates"):
            chat = (u.get("message") or {}).get("chat") or {}
            if chat.get("type") == "private":
                state["chat_id"] = chat["id"]
                break
        else:
            sys.exit("Open your bot in Telegram, press Start (or send it any message), then run this again.")
    return state["chat_id"]


def dot(j):
    s = j["salary"]
    if not s:
        return "⚪"
    return "🟢" if (s["high"] or s["low"]) >= TARGET_SALARY else "🟡"


def render(j):
    e = lambda x: html.escape(str(x or ""), quote=True)
    s = j["salary"]
    pay = s["text"] if s else "salary not stated"
    if s and not s["high"] and s["low"] < MIN_SALARY:
        pay += " ⚠️ starts below your minimum"
    head = f'{dot(j)} <a href="{e(j["url"])}">{e(j["title"][:120])}</a>'
    if j["company"]:
        head += f" — {e(j['company'][:60])}"
    tail = " · ".join(e(x) for x in (pay, j["place"], j["note"], j["source"]) if x)
    return f"{head}\n{tail}"


# ------------------------------ main ------------------------------

def same_job_key(j):
    """The same vacancy posted on two sites gets the same key."""
    if not j["company"]:
        return None
    clean = lambda x: re.sub(r"[^0-9a-zа-яё]+", "", re.sub(r"\b(тоо|ао|оао|llp|llc|ltd|inc|тм)\b", "", x.lower()))
    return f"{clean(j['title'])}|{clean(j['company'])}"


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def main():
    if not TOKEN and not DRY_RUN:
        sys.exit("The TELEGRAM_TOKEN secret is missing: repository Settings > Secrets and variables > Actions.")
    state = load_state()
    first_run = not state.get("seen")
    seen = state.setdefault("seen", {})
    chat = find_chat(state)
    days = 7 if first_run else 3

    fresh, status, taken = [], {}, set()
    posted = {}                         # "title|company" -> sites where it was already seen
    for k in seen:
        if "|" in k and "@@" in k:
            same, site = k.rsplit("@@", 1)
            posted.setdefault(same, set()).add(site)
    for name, fetch in SOURCES.items():
        if name in SOURCES_OFF:
            continue
        try:
            jobs, read = fetch(days)
        except Exception as ex:
            reason = f"HTTP {ex.response.status_code}" if isinstance(ex, requests.HTTPError) and ex.response is not None \
                else type(ex).__name__ if isinstance(ex, requests.RequestException) else str(ex)[:90]
            status[name] = {"ok": False, "text": reason}
            print(f"{name}: FAILED: {reason}")
            continue
        good = 0
        for j in jobs:
            if not j["url"] or not title_ok(j["title"]) or not salary_ok(j["salary"]):
                continue
            keys, same = {j["uid"]}, same_job_key(j)
            # One company can have several openings with one title on the same site,
            # so title + company only counts as a repeat when it comes from another site.
            already = j["uid"] in seen or j["uid"] in taken or bool(posted.get(same, set()) - {j["source"]})
            taken.add(j["uid"])
            if same:
                keys.add(f"{same}@@{j['source']}")
                posted.setdefault(same, set()).add(j["source"])
            if already:
                for k in keys & seen.keys():
                    seen[k] = NOW.date().isoformat()   # still online: keep remembering it
                continue
            good += 1
            fresh.append((j, keys))
        status[name] = {"ok": read > 0, "text": f"{read} read, {good} new for you" if read else "nothing found"}
        print(f"{name}: {status[name]['text']}")

    fresh.sort(key=lambda x: {"🟢": 0, "⚪": 1, "🟡": 2}[dot(x[0])])
    try:
        if fresh:
            head = f"<b>{len(fresh)} new vacanc{'y' if len(fresh) == 1 else 'ies'}</b>\n\n"
            chunk, keys_in_chunk = head, set()
            for j, keys in fresh:
                block = render(j) + "\n\n"
                if len(chunk) + len(block) > 3800:
                    send(chat, chunk.strip())
                    seen.update({k: NOW.date().isoformat() for k in keys_in_chunk})
                    chunk, keys_in_chunk = "", set()
                chunk += block
                keys_in_chunk |= keys
            send(chat, chunk.strip())
            seen.update({k: NOW.date().isoformat() for k in keys_in_chunk})

        old = state.get("status", {})
        changed = [n for n in status if n in old and old[n] != status[n]["ok"]]
        if first_run or MANUAL:
            send(chat, "<b>Sources checked</b>\n" + "\n".join(
                f"{'✅' if s['ok'] else '❌'} {html.escape(n)}: {html.escape(s['text'])}" for n, s in status.items()))
        elif changed:
            send(chat, "<b>Source changes</b>\n" + "\n".join(
                f"{'✅ working again' if status[n]['ok'] else '❌ stopped working'}: {html.escape(n)} "
                f"({html.escape(status[n]['text'])})" for n in changed))
        state["status"] = {n: s["ok"] for n, s in status.items()}
    finally:
        cutoff = (NOW - timedelta(days=60)).date().isoformat()
        state["seen"] = {k: d for k, d in seen.items() if d >= cutoff}
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=0, sort_keys=True)


if __name__ == "__main__":
    main()
