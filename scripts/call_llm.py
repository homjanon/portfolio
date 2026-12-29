#!/usr/bin/env python3
"""
调用 LLM 生成日报（三层冗余链，2026-11-25 起）：
  ① 主模型: Agnes agnes-3.0-flash (AGNES_API_KEY)
  ② 备选: Google Gemini 3.5 Flash-Lite (GEMINI_API_KEY)
  ③ 兜底: 商汤 SenseNova 6.9 Flash (SENSENOVA_API_KEY)

（2026-12-25：③ 商汤模型由 DeepSeek-V4.1-Flash / deepseek-flash 换为同平台
  SenseNova 6.9 Flash / sensenova-6.9-flash；douban-tracker 12-23 同款。）

⚠️ 2026-11-15 移除原第 ② 层 Gemini 3.8 Flash（polo 决定）：最近 6 次 CI 实测调用 5 次、
   成功 0 次（Timeout / HTTP 503），且每次白耗 2 次重试、把导语生成拖后到商汤 —— 直接删层，
   链路变 3 层。GEMINI_API_KEY 保留（现第 ② 层仍用）。

用法: python3 scripts/call_llm.py
  读取 prompt/daily_report_prompt.txt (system) + data_*.json (user)
  输出: report.md
"""

import os, sys, json, glob, time, requests, re
from datetime import datetime, timezone, timedelta

PROMPT_PATH = os.path.join(os.path.dirname(__file__), "..", "prompt", "daily_report_prompt.txt")
BEIJING = timezone(timedelta(hours=8))
_WEEKDAYS = ["一", "二", "三", "四", "五", "六", "日"]
LLM_CONFIGS = [
    {
        # ① 主模型：Agnes 3.0 Flash（2026-11-25 由 agnes-2.5-flash 升级）
        #   动因：Agnes 官方公告 agnes-2.5-flash 于 **2026-11-30 下线**，新一代默认对话模型为
        #   agnes-3.0-flash（512K 上下文 / 最大输出 65,536，当前免费）。
        # ⚠️ 3.0 是**推理模型**：2026-09-19 曾实测长日报（system 15K + user 58K ≈ 74K 字符）
        #   单次生成 90s 超时 → 当时直接回退 2.5，并把 _THINKING_OFF_BACKENDS 置空。
        #   本次不靠回退，改为**启用关闭思考**：_THINKING_OFF_BACKENDS 已加入本后端，
        #   _call_llm 会发 `chat_template_kwargs={"enable_thinking": false}`（官方 chat template 支持），
        #   把耗时压回非推理档。
        # ⚠️ 若首轮 CI 仍见 90s 超时 → 说明该开关在 apihub 端点未生效。应急：把 model 临时改回
        #   `agnes-2.5-flash`（11-30 前仍可用），主力交给 ② Gemini；同时向 Agnes 反馈。
        # 响应字段可能放 reasoning/reasoning_content → _call_llm 已做 content or reasoning 兼容。
        # ⚠️ name 与 scripts/md_to_script.py 的 _SCRIPT_ORDER 按字符串精确匹配，两处必须同步改。
        "name": "Agnes agnes-3.0-flash",
        "api_url": "https://apihub.agnes-ai.com/v1/chat/completions",
        "api_key_env": "AGNES_API_KEY",
        "model": "agnes-3.0-flash",
    },
    {
        # ② 备选：Google Gemini 3.5 Flash-Lite（2026-11-25 由 ③ 升为 ②）
        #   3.5 Flash-Lite 是 3.1 Flash-Lite 的同档继任者（2026-07-21 发布，稳定版，EOL ≥2027-07-21），
        #   1,048,576 输入 / 65,536 输出，官方称输出 350 tok/s；3.1-flash-lite 官方退役窗口 2027-05-07 起
        #   实测（74K 字符量级）6/6 通过、14.5–24.1s，比商汤层更稳，故提到 ② 承接主模型超时。
        # ⚠️ 本层独占 GEMINI_API_KEY（Gemini 3.8 Flash 已于 2026-11-15 移除，无共用配额池问题）。
        "name": "Gemini 3.5 Flash-Lite",
        "api_url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "api_key_env": "GEMINI_API_KEY",
        "model": "gemini-3.5-flash-lite",
    },
    {
        # ③ 兜底：商汤 SenseNova 6.9 Flash（2026-12-25 由 DeepSeek-V4.1-Flash 换为同平台新模型）
        #   2026-12-25：`deepseek-flash` → `sensenova-6.9-flash`（同平台 / 同 SENSENOVA_API_KEY /
        #   同端点，reasoning_effort=low 兼容；douban-tracker 2026-12-23 已先行切换）。
        #   沿革：2026-11-15 deepseek-v4-flash → deepseek-flash；2026-11-25 由 ② 降为 ③。
        # reasoning_effort=low 轻思考：实测 content 稳定非空。
        #   降为兜底的原因不变：免费档限流偏紧，不适合承接每一轮主力请求；作末位兜底仍可用。
        # ⚠️ name 变更必须同步 md_to_script.py 的 _SCRIPT_ORDER 与 _REASONING_EFFORT_BACKENDS
        "name": "SenseNova 6.9 Flash",
        "api_url": "https://token.sensenova.cn/v1/chat/completions",
        "api_key_env": "SENSENOVA_API_KEY",
        "model": "sensenova-6.9-flash",
    },
]

# 已知支持 reasoning_effort 的后端（轻思考：大幅降延迟，且避免长思考导致 content 为空）
# 用白名单而非写死在函数里：将来增删模型只改此处，函数体不动
_REASONING_EFFORT_BACKENDS = {"SenseNova 6.9 Flash"}
# 推理模型白名单：这些模型需关闭内部思考（chat_template_kwargs.enable_thinking=false），
# 否则先消费 output tokens 挤空可见输出、且长输入下耗时不可控。
# 2026-11-25 起启用：Agnes 3.0 Flash 是推理模型（2.5 于 11-30 下线必须升级），
#   2026-09-19 曾在未关思考的情况下实测 74K 字符长输入 90s 超时；本开关是当时就备好的解法，
#   现在正式启用。若首轮 CI 仍超时 → 说明 apihub 端点未识别该参数，需回退 2.5 或改走 ② Gemini。
_THINKING_OFF_BACKENDS = {"Agnes agnes-3.0-flash"}


def _dedup_top20_links(text):
    """Top20 块内同链接去重：同一原文链接（news.google.com 重定向）重复出现时仅保留第一条，
    并重新连续编号（删除后不产生断号）。防御 LLM 幻觉复制（把同一条候选输出两遍）。
    """
    # 仅处理含「全球 Top20」的板块
    if 'Top20' not in text:
        return text
    # 逐条新闻行形如：N. **标题**：内容。（[媒体](链接)） 或 N. **标题**：内容（[媒体](链接)）
    line_re = re.compile(
        r'^(\d+)\.\s+\*\*([^*]+)\*\*[：:](.*?)（\[[^\]]+\]\(([^)]+)\)）\s*$',
        re.MULTILINE
    )
    seen_links = set()
    seq = [0]
    removed = [0]
    def _repl(m):
        link = m.group(4)
        if link in seen_links:
            removed[0] += 1
            return ''  # 删除整行
        seen_links.add(link)
        seq[0] += 1
        # 仅替换行首序号（保留 **标题**/正文/媒体名/链接原样）
        return re.sub(r'^\d+\.\s+', f'{seq[0]}. ', m.group(0), count=1)
    out = line_re.sub(_repl, text)
    # 清理删除后留下的空行
    out = re.sub(r'\n{3,}', '\n\n', out)
    if removed[0]:
        print(f"  🧹 Top20 同链接去重：移除 {removed[0]} 条重复新闻（已重新编号）")
    return out


def _call_llm(api_url, api_key, model, system, user, timeout=90, extra_headers=None, name=None):
    """通用 OpenAI 兼容 LLM 调用器，含快速退避重试。

    单模型最多尝试 MAX_ATTEMPTS=2 次（失败2次即切下一个模型）；
    重试间隔短（2s/4s），请求超时 90s，避免单次挂起拖慢整体生成。

    永久性错误（403 无权限 / 404 模型不存在 / 410 模型已下线）不重试，
    立即抛出让上层切换下一模型——这类错误重试不会自愈，只会白白拖延，
    且日志里容易被当成普通异常忽略（2026-09-11 MiniMax-M3 EOL 事故复盘）。
    """
    headers = {"Authorization": f"Bearer {api_key}"}
    if extra_headers:
        headers.update(extra_headers)
    payload = {
        "model": model,
        "temperature": 0.3,
            "max_tokens": 16000,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    # reasoning_effort=low：轻思考。商汤 DeepSeek-V4-Flash 实测 12s→2.6s 且内容稳定非空
    if name in _REASONING_EFFORT_BACKENDS:
        payload["reasoning_effort"] = "low"
    # enable_thinking=false：关闭推理模型的内部思考（agnes-3.0 等），避免思考挤空可见输出
    if name in _THINKING_OFF_BACKENDS:
        payload["chat_template_kwargs"] = {"enable_thinking": False}

    # 永久性错误状态码：模型不存在/已下线/无权限，重试无意义
    PERMANENT_CODES = {403, 404, 410}

    last_exc = None
    MAX_ATTEMPTS = 2  # 失败2次即切下一模型
    for attempt in range(MAX_ATTEMPTS):
        resp = None
        try:
            resp = requests.post(
                api_url,
                headers=headers,
                json=payload,
                timeout=timeout,
            )
        except requests.exceptions.Timeout:
            last_exc = "Timeout"
            print(f"    ⏱ 超时 (attempt {attempt+1}/{MAX_ATTEMPTS}, 请求超时 {timeout}s)")
        except Exception as e:
            # 网络层异常（连接失败/DNS/TLS 等）：可重试
            last_exc = str(e)
            print(f"    ⚠️ 失败: {e} (attempt {attempt+1}/{MAX_ATTEMPTS})")
        else:
            # ---- 请求已返回，以下分支互斥且不使用任何「可能被异常捕获顺序影响」的控制流 ----
            if resp.status_code == 200:
                # 字段兼容（2026-09-12）：部分平台（如商汤 SenseNova 6.9 Flash，现 model=sensenova-6.9-flash）
                # 把答案放在 reasoning_content / reasoning，content 可能为空字符串 → 依次回退，
                # 避免「HTTP 200 但内容为空」被上层误判为「输出过短」而白丢一层兜底
                _msg = resp.json()["choices"][0].get("message") or {}
                return (_msg.get("content") or _msg.get("reasoning_content")
                        or _msg.get("reasoning") or "")
            if resp.status_code in PERMANENT_CODES:
                # 永久性错误：不重试、不等待，立即抛出让上层切换下一模型
                _body = resp.text[:300] if isinstance(resp.text, str) else ""
                print(f"    🚫 模型不可用（HTTP {resp.status_code}，不重试，直接切换下一模型）: {_body}")
                raise RuntimeError(
                    f"模型已下线/不存在/无权限（HTTP {resp.status_code}），切换下一模型"
                )
            if resp.status_code == 429:
                wait = int(resp.headers.get("Retry-After", 2 * (attempt + 1)))
                print(f"    429 限流，等待 {wait}s...")
                time.sleep(wait)
                last_exc = "HTTP 429 限流"
            else:
                # 非 200：打印状态码与响应体前 600 字符，便于定位（如 401 密钥无效）
                _body = resp.text[:600] if isinstance(resp.text, str) else ""
                print(f"    ⚠️ HTTP {resp.status_code} 响应: {_body}")
                last_exc = f"HTTP {resp.status_code}"
        # 仅非末次尝试后退避，避免最终失败后多余等待
        if attempt < MAX_ATTEMPTS - 1:
            _backoff = 2 * (attempt + 1)  # 2s, 4s
            print(f"    ↳ {_backoff}s 后重试")
            time.sleep(_backoff)
    raise RuntimeError(f"LLM 调用失败（{MAX_ATTEMPTS}次后切换下一模型）: {last_exc}")



_LEAD_SYSTEM = (
    "你是新闻编辑。下面给你一篇已完成的金融日报正文。请基于且仅基于正文内容，为它写「今日定性导语」。\n"
    "要求：\n"
    "- {mode_req}\n"
    "- 整体 4–6 句连贯文字（句数随上一条分配），直接给结论性要点，不逐条复述\n"
    "- 单行输出（不要任何换行）；只输出导语正文本身，不要带「**今日定性导语**：」前缀\n"
    "- 只能归纳正文中出现的信息，严禁引入正文之外的任何新闻或数据\n"
    "- 涨跌幅用 ↑/↓ 箭头配合百分比，核心数字加粗（沿用正文写法）"
)


def _gen_lead(report_text, used_idx, mode):
    """导语二次生成：模型 = 正文生成模型的下一位（循环映射，polo 2026-09-27 拍板）。
    输入只有 report 正文——候选池等原始数据物理不可见，从根源杜绝导语掺杂。
    降级链：指定模型重试 1 次 → 链内顺延 → 全部失败则机械兜底（正文 Top20 前 3 条标题拼接）。"""
    n = len(LLM_CONFIGS)
    mode_req = ("用一句话概括当日市场涨跌（占导语篇幅 40% 以内），随后用 3–5 句写新闻主线（占导语篇幅 60% 以上）"
                if "完整" in mode else
                "以当日新闻要点为主线，列 3–5 条新闻主线（当日无行情数据，不得编造行情/资金数字）")
    sys_p = _LEAD_SYSTEM.replace("{mode_req}", mode_req)
    # 机械兜底素材（先备好）
    titles = re.findall(r"^\s*\d+\.\s+\*\*(.+?)\*\*", report_text, re.M)[:3]
    fallback = "今日新闻主线：" + "；".join(
        f"{'一二三四'[i]}是{t}" for i, t in enumerate(titles)) + "。"
    for off in range(n):
        idx = (used_idx + 1 + off) % n
        llm = LLM_CONFIGS[idx]
        api_key = os.environ.get(llm["api_key_env"])
        if not api_key:
            print(f"  ⏭️ 导语模型 {llm['name']}: 环境变量未设置，顺延下一位")
            continue
        for attempt in (1, 2):
            try:
                lead = _call_llm(
                    llm["api_url"], api_key, llm["model"], sys_p, report_text,
                    extra_headers=llm.get("extra_headers"),
                    name=llm["name"] + "(导语)",
                )
            except Exception as e:
                print(f"  ❌ 导语调用 {llm['name']} 第{attempt}次失败: {str(e)[:90]}")
                time.sleep(2)
                continue
            lead = re.sub(r"\s+", " ", (lead or "").strip()).strip()
            lead = lead.strip("*").strip()  # 防模型把整句加粗
            if len(lead) < 30:
                print(f"  ❌ 导语过短（{len(lead)} 字），视为失败")
                continue
            if len(lead) > 400:
                lead = lead[:397] + "…"
            print(f"  ✅ 导语生成: {llm['name']}（{len(lead)} 字）")
            return lead
    print("  ⚠️ 导语 LLM 全部失败 → 机械兜底（正文 Top20 前 3 条标题拼接）")
    return fallback


def main():
    # 1. 读取 system prompt
    if not os.path.exists(PROMPT_PATH):
        print(f"❌ 未找到 prompt 文件: {PROMPT_PATH}")
        sys.exit(1)
    system = open(PROMPT_PATH, encoding="utf-8").read()
    print(f"📄 读取 prompt: {len(system)} 字符")

    # 1a. 注入当前报告日期（今天，不是昨天）到 prompt
    _now = datetime.now(BEIJING)
    _report_date_str = f"{_now.year}年{_now.month}月{_now.day}日 星期{_WEEKDAYS[_now.weekday()]}"
    system = system.replace("__REPORT_DATE__", _report_date_str)

    # 1b. 模式自动判定（三市场交易日历）
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from trading_calendar import market_flags
    flags = market_flags()
    mode = flags["mode"]
    system = system.replace("__MODE__", mode)
    # 注入三市场开市标志，供 prompt 感知哪些市场有数据
    system = system.replace("__A_OPEN__",  "是" if flags["a_open"]  else "否")
    system = system.replace("__U_OPEN__",  "是" if flags["u_open"]  else "否")
    system = system.replace("__HK_OPEN__", "是" if flags["hk_open"] else "否")

    # 1c. 收盘日期标注（MarketDateResolver：按市场解析业务日期 + 北京时间收盘标注）
    _labels = {
        "A_CLOSE": "前一日", "HK_CLOSE": "前一日",
        "US_CLOSE": "当日凌晨", "GLOBAL_CLOSE": "前一日",
    }
    try:
        from market_date_resolver import MarketDateResolver
        _resolver = MarketDateResolver()
        _labels.update({
            "A_CLOSE": _resolver.get_close_label("cn"),
            "HK_CLOSE": _resolver.get_close_label("hk"),
            "US_CLOSE": _resolver.get_close_label("us"),
            "GLOBAL_CLOSE": _resolver.get_close_label("jp"),  # 日经/韩国/欧洲同为前一日
        })
    except Exception as e:
        print(f"  ⚠️ 收盘标注解析失败({e})，使用兜底标注")
    system = system.replace("__A_CLOSE__", _labels["A_CLOSE"])
    system = system.replace("__HK_CLOSE__", _labels["HK_CLOSE"])
    system = system.replace("__US_CLOSE__", _labels["US_CLOSE"])
    system = system.replace("__GLOBAL_CLOSE__", _labels["GLOBAL_CLOSE"])
    print(f"🏷️ 收盘标注: A={_labels['A_CLOSE']} HK={_labels['HK_CLOSE']} US={_labels['US_CLOSE']} 全球={_labels['GLOBAL_CLOSE']} | 报告日期={_report_date_str}")

    y = flags["yesterday"]
    print(f"📋 执行模式: {mode}（参考日 {y} 星期{'一二三四五六日'[y.weekday()]}，"
          f"A股:{'✅' if flags['a_open'] else '❌'} 美股:{'✅' if flags['u_open'] else '❌'} 港股:{'✅' if flags['hk_open'] else '❌'}）")

    # 2. 读取所有 data_*.json 作为 user 消息
    blocks = []
    json_files = sorted(glob.glob("data_*.json"))
    if not json_files:
        print("⚠️ 未找到 data_*.json 文件，user 消息将为空")
    for fp in json_files:
        try:
            with open(fp, encoding="utf-8") as f:
                content = f.read()
            blocks.append(
                f"## 预抓取数据: {os.path.basename(fp)}\n```json\n{content}\n```"
            )
            print(f"  📊 加载 {os.path.basename(fp)} ({len(content)} 字符)")
        except Exception as e:
            blocks.append(f"## {fp} 读取失败: {e}")
            print(f"  ⚠️  {fp} 读取失败: {e}")

    user = "\n\n".join(blocks)
    # input-size guardrail: if over threshold, drop least-critical blocks by priority (graceful degrade)
    _MAX_USER = 120000
    if len(user) > _MAX_USER:
        import re as _re
        def _pri(b):
            for k, v in (("data_market", 100), ("data_valuation", 95), ("data_news", 85),
                          ("data_holdings", 70), ("data_extra", 60), ("data_deep", 50)):
                if k in b:
                    return v
            return 80
        def _bn(b):
            m = _re.search(r"## 预抓取数据: (\S+)", b)
            return m.group(1) if m else "?"
        _sorted = sorted(blocks, key=_pri)
        _kept, _cur, _drop = [], 0, []
        for b in _sorted:
            if _cur + len(b) <= _MAX_USER or not _kept:
                _kept.append(b); _cur += len(b)
            else:
                _drop.append(_bn(b))
        if _drop:
            print(f"  [warn] input > {_MAX_USER} chars, dropped low-priority blocks: {', '.join(_drop)}")
        blocks = sorted(_kept, key=lambda x: user.find(x))
        user = "\n\n".join(blocks)
    print(f"📦 user 消息: {len(user)} 字符，来自 {len(json_files)} 个 JSON 文件")

    # 3. 主 LLM → 兜底 LLM（含"近空输出"校验：过短视为失败，自动切下一模型）
    MIN_CHARS = 500  # 报告有效最低字符数；低于此判定为失败，避免空白被静默提交
    content = None
    _used_idx = None
    for _i_llm, llm in enumerate(LLM_CONFIGS):
        api_key = os.environ.get(llm["api_key_env"])
        if not api_key:
            print(f"⏭️  跳过 {llm['name']}: 环境变量 {llm['api_key_env']} 未设置")
            continue
        print(f"🤖 调用 {llm['name']} ({llm['model']})...")
        try:
            raw = _call_llm(
                llm["api_url"], api_key, llm["model"], system, user,
                extra_headers=llm.get("extra_headers"),
                name=llm["name"],
            )
        except Exception as e:
            print(f"❌ {llm['name']} 调用异常: {e}")
            content = None
            continue
        if not raw or not raw.strip():
            print(f"❌ {llm['name']} 返回空内容，视为失败")
            content = None
            continue
        # 后处理: 移除 markdown 代码块围栏 和 LLM 前置废话
        c = raw.strip()
        if c.startswith("```markdown"):
            c = c[len("```markdown"):].strip()
        elif c.startswith("```"):
            c = c[3:].strip()
        if c.endswith("```"):
            c = c[:-3].strip()
        # 删除第一个 # 或 ## 标题之前的所有文字（去掉 LLM 的输出前确认语等废话）
        _heading_match = re.search(r'^#{1,6}\s', c, re.MULTILINE)
        if _heading_match and _heading_match.start() > 0:
            c = c[_heading_match.start():]
        # 删除各板块开头的数据时间戳行（> 数据时间：YYYY-MM-DD HH:MM）
        c = re.sub(r'>\s*数据时间[：:]\s*\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}\s*\n?', '', c)
        # 删除顶部的查询时间行（**查询时间**：...）
        c = re.sub(r'\*\*查询时间\*\*[：:][^\n]*\n?', '', c)
        # 删除底部「数据来源」/「来源声明」声明行（prompt 已禁止输出，此处兜底，与阅读版 md_to_reader 对齐）
        # 兼容 **数据来源**： 与 数据来源： 两种写法（粗体标记可能夹在关键词与冒号之间）
        c = re.sub(r'(?m)^\s*\*?\*?数据来源\*?\*?\s*[：:].*$\n?', '', c)
        c = re.sub(r'(?m)^\s*\*?\*?来源声明\*?\*?\s*[：:].*$\n?', '', c)
        if len(c) < MIN_CHARS:
            print(f"❌ {llm['name']} 输出过短 ({len(c)} 字符 < {MIN_CHARS})，视为失败，切换下一模型")
            content = None
            continue
        # 骨架合规闸门（2026-12-29）：正常日报骨架必有 `## ` 二级标题（完整/精简模式皆然）。
        # 无二级标题 = 模型跑偏出的"简报体"（12-29 06:30 Agnes 3.0 只回了 647 字符
        # `### 1. 港股市场…` 摘要，字数过了 MIN_CHARS 却被当成功）→ 判失败，自动切下一模型
        if not re.search(r"(?m)^##\s", c):
            print(f"❌ {llm['name']} 未按报告骨架输出（无 ## 二级标题，{len(c)} 字符），视为失败，切换下一模型")
            content = None
            continue
        content = c
        # Top20 同链接去重（防 LLM 幻觉复制同一条新闻；对 HTML/广播稿链路无副作用）
        content = _dedup_top20_links(content)
        _used_idx = _i_llm
        print(f"✅ {llm['name']} 成功（{len(content)} 字符）")
        break

    if content is None:
        print("❌ 所有 LLM 均失败或输出过短，无法生成报告，终止以免提交空白")
        sys.exit(1)

    # 3b. 导语二次生成（模型 = 正文模型的下一位循环；输入仅正文——候选池物理不可见）
    lead = _gen_lead(content, _used_idx if _used_idx is not None else 0, mode)
    if "__LEAD__" in content:
        content = content.replace("__LEAD__", lead)
    else:
        # LLM 未按骨架输出占位符 → 三级兜底插入（2026-12-29）
        #   ① 查询时间行之后 ② 找不到该行 → 插到正文最前（第一个 ## 之前）
        #   ⚠️ 必须确认真的插进去了再打日志：旧版 re.sub 不匹配时也会打印「已插入」，
        #      2026-12-29 两次正文缺头部（无查询时间行）→ 正则静默不匹配 → 导语凭空消失却报成功
        _lead_line = "**今日定性导语**：" + lead
        _m = re.search(r"(?m)^[>*\s]*查询时间[^\n]*(?:\n|\Z)", content)
        if _m:
            content = content[:_m.end()] + "\n" + _lead_line + "\n" + content[_m.end():]
            _how = "查询时间行后"
        else:
            _m2 = re.search(r"(?m)^##\s", content)
            _pos = _m2.start() if _m2 else 0
            content = content[:_pos] + _lead_line + "\n\n" + content[_pos:]
            _how = "正文最前（正文缺查询时间行）"
        if _lead_line not in content:
            print("  ❌ 导语兜底插入失败（未能在正文中定位插入点）—— 导语将丢失")
        else:
            print(f"  ⚠️ 正文未含 __LEAD__ 占位符 → 导语兜底插入（{_how}）")

    # 4. 写入 report.md
    out_path = "report.md"
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(content)
    lines = content.count("\n") + 1
    print(f"📝 报告已写入 {out_path} ({len(content)} 字符, {lines} 行)")


if __name__ == "__main__":
    main()