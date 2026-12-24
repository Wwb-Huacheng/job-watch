# -*- coding: utf-8 -*-
"""
职友集招聘监控
================================
功能：
  1. 从职友集(www.jobui.com)抓取你关心的岗位的第一页职位
  2. 只保留"今天新出现"的职位（靠 seen.json 记住之前见过的）
  3. 把新增职位追加写进 result.md（手机/电脑都能看）
  4. 如果配置了微信推送 key，就顺便把摘要推到微信（Server酱）

特点：
  - 只用 Python 自带的标准库，不用 pip install 任何东西
  - 每次运行只请求 1 次网页，对目标网站友好，不容易被拦

用法：
  python main.py
"""

import gzip
import html
import json
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

# ---------------------------------------------------------------------------
# 1. 读配置
# ---------------------------------------------------------------------------
HERE = Path(__file__).parent          # 脚本所在目录（所有文件都放这里）
CONFIG_FILE = HERE / "config.json"
SEEN_FILE = HERE / "seen.json"        # 记住已经见过的职位 id
RESULT_FILE = HERE / "result.md"      # 输出：职位流水账

def load_config():
    """读取 config.json；如果文件不存在，就创建一个默认的。"""
    if not CONFIG_FILE.exists():
        default = {
            "关键词": "Python",     # 想监控的岗位关键词
            "城市": "全国",         # 城市名，例如 "北京" / "上海" / "全国"
            "排除词": ["培训", "招生"],  # 标题里含这些词的职位会被过滤掉
            "微信推送key": ""       # 可留空；填了 Server酱 key 就推送到微信
        }
        CONFIG_FILE.write_text(
            json.dumps(default, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print("已生成默认配置文件 config.json，可以按需修改")
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 2. 抓网页
# ---------------------------------------------------------------------------
def fetch(url):
    """
    用浏览器身份请求一个网页，返回解码后的 HTML 文本。
    服务器有时会返回 gzip 压缩内容，这里顺便解压。
    """
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read()
    if raw[:2] == b"\x1f\x8b":        # gzip 魔数，说明内容被压缩了
        raw = gzip.decompress(raw)
    return raw.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# 3. 解析 HTML（用正则从固定的页面结构里抠字段）
# ---------------------------------------------------------------------------
def clean_text(s):
    """去掉 HTML 标签和多余空白，例如 '<strong>Python</strong>测试' -> 'Python测试'"""
    s = re.sub(r"<[^>]+>", "", s)
    return html.unescape(s).strip()


def parse_jobs(page_html):
    """
    把页面 HTML 切成一个个职位块，每个块里抠出：
    标题 / 链接 / 公司 / 经验 / 学历 / 工资 / 更新时间
    """
    jobs = []
    # 每个职位都包在 <div class="c-job-list"> 里，按它切开
    blocks = re.split(r'<div class="c-job-list">', page_html)[1:]

    for block in blocks:
        job = {}

        # 职位链接和 id：<a class="job-name" href="/job/314911377/">
        m = re.search(r'<a class="job-name" href="(/job/\d+/)', block)
        if not m:
            continue
        job["id"] = m.group(1).split("/")[2]
        job["链接"] = "https://www.jobui.com" + m.group(1)

        # 标题：<h3><strong>Python</strong>测试</h3>
        m = re.search(r"<h3>(.*?)</h3>", block, re.S)
        job["标题"] = clean_text(m.group(1)) if m else ""

        # 公司：<a class="job-company-name" ... title="公司名">
        # 注意：页面里这个 title 是"公司名招聘"，所以把尾巴上的"招聘"去掉
        m = re.search(r'<a class="job-company-name"[^>]*title="([^"]*)"', block)
        job["公司"] = re.sub(r"招聘$", "", html.unescape(m.group(1))) if m else ""

        # 经验 / 学历 / 工资（这页面上顺序固定，各自带 title 属性）
        m = re.search(r'title="工作经验要求[^"]*">\s*<span>([^<]*)</span>', block)
        job["经验"] = m.group(1).strip() if m else "不限"
        m = re.search(r'title="学历要求[^"]*">\s*<span>([^<]*)</span>', block)
        job["学历"] = m.group(1).strip() if m else "不限"
        m = re.search(r'<span class="job-pay-text">([^<]*)</span>', block)
        job["工资"] = m.group(1).strip() if m else "面议"

        # 更新时间：<div class="job-add-date">9天前</div>
        m = re.search(r'job-add-date">([^<]*)</div>', block)
        job["更新"] = m.group(1).strip() if m else ""

        jobs.append(job)

    return jobs


# ---------------------------------------------------------------------------
# 4. 过滤 + 去重
# ---------------------------------------------------------------------------
def load_seen():
    """读 seen.json；没有就返回空集合。"""
    if SEEN_FILE.exists():
        return set(json.loads(SEEN_FILE.read_text(encoding="utf-8")))
    return set()


def save_seen(ids):
    SEEN_FILE.write_text(json.dumps(sorted(ids), ensure_ascii=False), encoding="utf-8")


def filter_jobs(jobs, exclude_words, seen):
    """返回：(今天新出现的职位列表)。同时更新 seen 集合。"""
    new_jobs = []
    for job in jobs:
        # 标题里含排除词 -> 扔掉（比如卖培训课的）
        if any(word in job["标题"] for word in exclude_words):
            continue
        # 之前见过 -> 跳过
        if job["id"] in seen:
            continue
        new_jobs.append(job)
        seen.add(job["id"])
    return new_jobs


# ---------------------------------------------------------------------------
# 5. 写结果文件
# ---------------------------------------------------------------------------
def write_result(new_jobs):
    """把今天的新职位追加进 result.md，按日期分节。"""
    today = time.strftime("%Y-%m-%d %H:%M")
    lines = [f"\n## {today} 更新（新增 {len(new_jobs)} 条）\n"]
    if not new_jobs:
        lines.append("今日无新增职位，之前见过的都在 seen.json 里记着。\n")
    for i, job in enumerate(new_jobs, 1):
        lines.append(
            f"{i}. [{job['标题']}]({job['链接']})  \n"
            f"   公司：{job['公司']} | 经验：{job['经验']} | "
            f"学历：{job['学历']} | 工资：{job['工资']} | 更新：{job['更新']}\n"
        )
    # 追加模式打开，历史记录都留着
    with RESULT_FILE.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return today, len(new_jobs)


# ---------------------------------------------------------------------------
# 6. 可选：推送到微信（Server酱）
# ---------------------------------------------------------------------------
def push_wechat(sendkey, title, content):
    """
    Server酱推送：https://sct.ftqq.com
    免费注册后拿到一个 SendKey，微信扫码绑定后，
    往这个接口 POST 一下，微信就会收到消息。
    """
    if not sendkey:
        return
    try:
        data = urllib.parse.urlencode({"title": title, "desp": content}).encode()
        req = urllib.request.Request(
            f"https://sctapi.ftqq.com/{sendkey}.send", data=data
        )
        urllib.request.urlopen(req, timeout=15)
        print("微信推送成功")
    except Exception as e:
        print(f"微信推送失败（不影响其他功能）：{e}")


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main():
    cfg = load_config()
    kw = cfg["关键词"]
    city = cfg["城市"]
    # 微信推送 key：优先用环境变量 SENDKEY（GitHub 上放 secret 更安全），
    # 没有环境变量时再用 config.json 里的值（本地跑时方便）
    sendkey = os.environ.get("SENDKEY") or cfg["微信推送key"]

    # 拼职友集搜索页地址，中文要 URL 编码
    url = (
        "https://www.jobui.com/jobs?"
        + urllib.parse.urlencode({"jobKw": kw, "cityKw": city})
    )
    print(f"正在抓取：{url}")

    page = fetch(url)
    if "c-job-list" not in page:
        # 偶尔会被验证码拦一下（一天只跑一次的话很少发生），等 90 秒重试一次
        print("第一次抓取疑似被拦截，等待 90 秒后重试一次……")
        time.sleep(90)
        page = fetch(url)

    # 重试后还是没有职位列表，就记录失败，不硬来
    if "c-job-list" not in page:
        msg = "⚠️ 这次抓到的东西里没有职位列表，可能被网站验证码拦截了。明天会自动再试。"
        print(msg)
        with RESULT_FILE.open("a", encoding="utf-8") as f:
            f.write(f"\n## {time.strftime('%Y-%m-%d %H:%M')} {msg}\n")
        push_wechat(sendkey, "招聘监控：抓取失败", msg)
        return

    jobs = parse_jobs(page)
    print(f"抓到 {len(jobs)} 个职位，正在过滤和去重……")

    seen = load_seen()
    new_jobs = filter_jobs(jobs, cfg["排除词"], seen)
    save_seen(seen)

    today, count = write_result(new_jobs)
    print(f"完成：新增 {count} 条，已写入 result.md")

    # 微信推送摘要
    if count:
        preview = "\n".join(
            f"- {j['标题']} | {j['公司']} | {j['工资']} | {j['链接']}"
            for j in new_jobs[:5]
        )
        push_wechat(sendkey, f"招聘监控：新增{count}条", preview)
    else:
        push_wechat(sendkey, "招聘监控：今日无新增", "一切正常。")


if __name__ == "__main__":
    main()
