# -*- coding: utf-8 -*-
"""
债券主体公告监控（云端版）
- 数据源：东方财富 债券官方公告(JSONP) + 东方财富全站资讯搜索(JSONP)，均免费、浏览器/脚本可直连
- 命中：标题/摘要中出现监控主体全称，且属于 公司债/私募债/承销招标 等债券动态
- 推送：邮件（SMTP）；支持夜间免打扰（安静时段攒着，到点批量发）
- 状态：state.json 记录已推送/已见的公告 id，避免重复；由 GitHub Actions 提交回仓库持久化
依赖：仅 Python 标准库，无需 pip install
"""
import json
import os
import re
import sys
import time
import smtplib
import urllib.request
import urllib.parse
from email.mime.text import MIMEText
from email.header import Header
from datetime import datetime, timezone, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ISSUERS_FILE = os.path.join(BASE_DIR, "issuers.txt")
STATE_FILE = os.path.join(BASE_DIR, "state.json")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# 默认监控主体（issuers.txt 不存在时使用）
DEFAULT_ISSUERS = [
    "厦门象屿商业保理有限责任公司", "深圳象屿商业保理有限责任公司",
    "东莞港控股集团有限公司", "东莞市东实实业集团有限公司", "东莞市谢岗控股集团有限公司",
    "广州工控资本管理有限公司", "江门市城市发展投资集团有限公司", "江门市企业资产经营有限公司",
    "阳山县公有资产投资运营集团有限公司", "焦作市国有资本运营（控股）集团有限公司",
    "南阳产业投资集团有限公司", "南阳粮食投资集团有限公司", "南阳交通农业发展有限公司",
    "南阳文旅体集团有限公司", "南阳城投控股有限公司", "南乐县国资运营管理集团有限公司",
    "濮阳国际产业投资有限公司", "商丘市铁路投资有限公司", "哈尔滨城投资控股有限公司",
    "湖北省宏泰金融投资控股有限公司", "武汉光谷联合产权交易所有限公司",
    "江西省铁路航空投资集团有限公司", "大连普泰能源集团有限公司", "西安经开金信控股有限公司",
    "绵阳忠茂投资控股有限责任公司", "北京贸华智世界城发展有限公司",
]

RE_TENDER = re.compile(r"承销|承销商|主承销商|招标|选聘|中标")
RE_SIMU = re.compile(r"私募|PPN|定向|非公开发行")
RE_GONGSI = re.compile(r"公司债|企业债|公司债券|企业债券")

SEARCH_QUERIES = [
    "公司债 承销商 招标",
    "私募债 PPN 承销 选聘",
    "债券 主承销商 中标",
    "公司债 发行 承销商",
]

BEIJING = timezone(timedelta(hours=8))


# ---------------- 工具函数 ----------------
def log(msg):
    print(f"[{datetime.now(BEIJING).strftime('%H:%M:%S')}] {msg}", flush=True)


def strip_html(s):
    return re.sub(r"<[^>]+>", "", s or "")


def http_get(url, timeout=20, referer="https://www.eastmoney.com/"):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Referer": referer,
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="ignore")


def parse_jsonp(txt):
    """解析 cb({...}) 或 {...}"""
    txt = (txt or "").strip()
    i = txt.find("(")
    if i > 0:
        inner = txt[i + 1:].rstrip()
        if inner.endswith(";"):
            inner = inner[:-1].rstrip()
        if inner.endswith(")"):
            inner = inner[:-1]
        return json.loads(inner)
    return json.loads(txt)


def fetch_with_retry(fetcher, retries=2):
    last_err = None
    for attempt in range(retries + 1):
        try:
            return fetcher()
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(2)
    raise last_err


# ---------------- 数据源 A：东方财富债券官方公告 ----------------
def fetch_official():
    out = []
    for page in range(1, 4):
        url = (f"https://np-anotice-stock.eastmoney.com/api/security/ann"
               f"?cb=cb&sr=-1&page_size=50&page_index={page}"
               f"&ann_type=BOND&client_source=web&f_node=0&s_node=0")
        try:
            j = fetch_with_retry(lambda u=url: parse_jsonp(http_get(u)))
            lst = (j.get("data") or {}).get("list") or []
            for it in lst:
                title = it.get("title") or ""
                codes = it.get("codes") or []
                code = codes[0].get("stock_code") if codes else ""
                art = it.get("art_code") or ""
                cols = [c.get("column_name") for c in (it.get("columns") or [])
                        if c and c.get("column_name")]
                detail = (f"https://data.eastmoney.com/notices/detail/{code}/{art}.html"
                          if code and art else "https://data.eastmoney.com/")
                out.append({
                    "id": "A_" + art,
                    "time": (it.get("display_time") or "")[:16],
                    "title": title,
                    "url": detail,
                    "summary": "、".join(cols),
                    "src": "东财债券公告",
                })
            if len(lst) < 50:
                break
        except Exception as e:
            log(f"[源A] 第{page}页抓取失败: {e}")
            break
    return out


# ---------------- 数据源 B：东方财富全站资讯搜索 ----------------
def fetch_search():
    out = []
    seen = set()
    for q in SEARCH_QUERIES:
        param_obj = {
            "uid": "", "keyword": q, "type": ["cmsArticleWebOld"],
            "client": "web", "clientType": "web", "clientVersion": "curr",
            "param": {"cmsArticleWebOld": {
                "searchScope": "default", "sort": "time",
                "pageIndex": 1, "pageSize": 20}},
        }
        param = urllib.parse.quote(json.dumps(param_obj, ensure_ascii=False))
        url = f"https://search-api-web.eastmoney.com/search/jsonp?cb=cb&param={param}"
        try:
            j = fetch_with_retry(lambda u=url: parse_jsonp(http_get(u, referer="https://so.eastmoney.com/")))
            arr = ((j.get("result") or {}).get("cmsArticleWebOld")) or []
            for it in arr:
                u = it.get("url") or ""
                if not u or u in seen:
                    continue
                seen.add(u)
                out.append({
                    "id": "B_" + (it.get("code") or u),
                    "time": (it.get("date") or "")[:16],
                    "title": strip_html(it.get("title") or ""),
                    "url": u,
                    "summary": strip_html(it.get("content") or ""),
                    "src": "东财资讯搜索",
                })
        except Exception as e:
            log(f"[源B] 查询[{q}]失败: {e}")
    return out


# ---------------- 主体匹配与分类 ----------------
def load_issuers():
    if os.path.exists(ISSUERS_FILE):
        with open(ISSUERS_FILE, encoding="utf-8") as f:
            names = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
        return names or DEFAULT_ISSUERS
    return DEFAULT_ISSUERS


def match_issuer(text, issuers):
    for name in issuers:
        if name and name in text:
            return name
    return None


def classify(text):
    if RE_TENDER.search(text):
        return "承销招标"
    if RE_SIMU.search(text):
        return "私募债"
    if RE_GONGSI.search(text):
        return "公司债"
    return "其他"


# ---------------- 状态持久化 ----------------
def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                st = json.load(f)
            st.setdefault("seen", {})
            st.setdefault("pending", [])
            return st
        except Exception:
            pass
    return {"seen": {}, "pending": []}


def save_state(state):
    # 限制 seen 体积，保留最近 3000 条
    seen = state.get("seen", {})
    if len(seen) > 3000:
        keys = list(seen.keys())
        for k in keys[:-3000]:
            del seen[k]
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


# ---------------- 邮件推送 ----------------
def is_quiet_hours():
    """北京时间 22:00-次日 08:00 为免打扰时段（需环境变量 QUIET_HOURS=1 开启）"""
    if os.environ.get("QUIET_HOURS", "").lower() not in ("1", "true", "yes"):
        return False
    h = datetime.now(BEIJING).hour
    return h >= 22 or h < 8


def send_email(hits):
    host = os.environ.get("SMTP_HOST", "").strip()
    port = int(os.environ.get("SMTP_PORT", "465") or "465")
    user = os.environ.get("SMTP_USER", "").strip()
    pwd = os.environ.get("SMTP_PASSWORD", "").strip()
    to = os.environ.get("EMAIL_TO", "").strip() or user
    if not all([host, user, pwd]):
        log("[邮件] 未配置 SMTP_HOST/SMTP_USER/SMTP_PASSWORD，跳过发送（仅记录命中）")
        return False

    lines = [f"监控到 {len(hits)} 条新的债券公告：", "=" * 50, ""]
    for it in hits:
        cat = classify((it.get("title") or "") + " " + (it.get("summary") or ""))
        lines.append(f"【{cat}】{it.get('issuer','')}")
        lines.append(f"时间：{it.get('time','')}")
        lines.append(f"标题：{it.get('title','')}")
        sm = it.get("summary") or ""
        if sm:
            lines.append(f"摘要：{sm[:200]}")
        lines.append(f"来源：{it.get('src','')}")
        lines.append(f"链接：{it.get('url','')}")
        lines.append("-" * 50)
    body = "\n".join(lines)

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(f"🔔 债券公告提醒 {len(hits)} 条", "utf-8")
    msg["From"] = user
    msg["To"] = to
    try:
        if port == 465:
            s = smtplib.SMTP_SSL(host, port, timeout=30)
        else:
            s = smtplib.SMTP(host, port, timeout=30)
            s.starttls()
        s.login(user, pwd)
        s.sendmail(user, [to], msg.as_string())
        s.quit()
        log(f"[邮件] 已发送 {len(hits)} 条到 {to}")
        return True
    except Exception as e:
        log(f"[邮件] 发送失败: {e}")
        return False


# ---------------- 主流程 ----------------
def main():
    issuers = load_issuers()
    state = load_state()
    first_run = not state.get("seen")
    log(f"监控主体 {len(issuers)} 家，已见记录 {len(state.get('seen',{}))} 条，待发 {len(state.get('pending',[]))} 条")

    items = fetch_official() + fetch_search()
    log(f"共拉取 {len(items)} 条（源A官方公告 + 源B资讯搜索）")

    new_hits = []
    hit_ids = set()
    for it in items:
        text = strip_html((it.get("title") or "") + " " + (it.get("summary") or ""))
        issuer = match_issuer(text, issuers)
        if not issuer:
            continue
        it["issuer"] = issuer
        hit_ids.add(it["id"])
        if it["id"] not in state["seen"]:
            new_hits.append(it)

    # 去重（同 id 可能被两个源抓到）
    dedup = {}
    for h in new_hits:
        dedup.setdefault(h["id"], h)
    new_hits = list(dedup.values())

    # 安静时段：攒到 pending，不发邮件，但标记 seen 避免重复累积
    quiet = is_quiet_hours()
    pending = state.get("pending", [])
    pending_ids = {p["id"] for p in pending}

    if quiet:
        for h in new_hits:
            if h["id"] not in pending_ids:
                pending.append(h)
                pending_ids.add(h["id"])
        state["pending"] = pending
        for h in new_hits:
            state["seen"][h["id"]] = True
        log(f"免打扰时段：本批 {len(new_hits)} 条已存入待发（累计待发 {len(pending)} 条），不发邮件")
    else:
        to_send = []
        # 先把历史 pending 发掉
        sent_ids = set()
        for p in pending:
            to_send.append(p)
            sent_ids.add(p["id"])
        for h in new_hits:
            if h["id"] not in sent_ids:
                to_send.append(h)
                sent_ids.add(h["id"])
        # 标记 seen
        for h in new_hits:
            state["seen"][h["id"]] = True
        state["pending"] = []
        if to_send:
            if first_run and not pending:
                log(f"首次运行：发现 {len(to_send)} 条近期命中，已入库不发邮件，避免历史公告轰炸")
            else:
                send_email(to_send)
        else:
            log("无新命中")

    state["updated"] = datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M:%S")
    save_state(state)
    log(f"完成：命中主体 {len(hit_ids)} 条，本轮新增 {len(new_hits)} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
