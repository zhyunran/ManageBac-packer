"""Teams 全量抓取 —— 用户零操作，把每个团队的每个频道的消息全读回来。

【为什么单独做这个模块】
    原来的 ``teams.py`` 只读「当前打开的那个频道」——
    要换频道就得让用户自己点，这不实用。

    用户的需求是：**打开组件就能看到 Teams 全部内容**，
    不需要自己去 Teams 网页里点来点去。

【怎么做到「不用点」】
    实测发现 Teams 支持频道级深度链接：

        https://teams.cloud.microsoft/l/channel/{channelId}

    直接导航过去，Teams 会自己加载该频道的消息。
    于是全量抓取变成两阶段：

        ① **枚举**：进每个团队（点团队卡片，一次），拿到频道列表 + 频道 ID
        ② **抓取**：对每个频道 ID 拼深度链接 → 导航 → 读 DOM

    阶段 ② 完全不依赖点击，快且稳。

【已实测的 DOM 选择器】（2025-09 验证于 teams.cloud.microsoft）
    [data-tid="message-pane-body"]                    消息面板
      └ [data-tid="channel-pane-viewport"]            滚动容器（虚拟列表）
         └ [data-tid="channel-pane-runway"]           消息跑道
            └ DIV (xN)                                每个是一条帖子
               └ [data-tid="channel-pane-message"]
                  ├ [data-tid="post-message-subheader"]   作者 + 时间 +「已编辑」
                  ├ H1/H2/H3                              帖子标题
                  ├ P                                     正文段落
                  └ [data-tid="response-surface"]
                     └ [data-tid="reply-message-header"]  回复作者 + 时间
    [data-tid="channel-list-item"]                    左侧频道项
    [data-tid^="channel-list-item-text-"]             频道名（data-tid 后缀是频道 ID）
    [data-tid$="-team-card"]                          团队卡片（data-tid 去掉后缀是团队 ID）
    [data-tid="channel-empty-state"]                  空频道提示

【边界】
  · 只读，绝不发消息、不点表情、不提交任何东西
  · 只抓**已渲染**的消息（Teams 是虚拟滚动，更早的需要往上滚才出现）
  · 读不到就保持原数据，不清空（防止页面改版把历史数据冲掉）
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

from . import config, store, teams, teams_scroll

log = logging.getLogger(
"teams_crawl")


# ── 取消（「停止」按钮）──────────────────────────────
#  ★ 深度归档最长要跑 90 分钟，以前完全停不下来 ——
#    只能等它自己结束，或者杀掉整个程序。
#  用一个 Event：read_channel 的滚动循环、crawl_all 的频道循环都会看它。
import threading as _threading

_CANCEL = _threading.Event()
_CACHE_LOCK = _threading.RLock()


def request_cancel() -> None:
    """请求停止当前抓取（下一次检查点生效，秒级）。"""
    _CANCEL.set()


def clear_cancel() -> None:
    """开始新一轮抓取前清掉上次的停止请求。"""
    _CANCEL.clear()


def cancelled() -> bool:
    return _CANCEL.is_set()


HOME_URL = "https://teams.cloud.microsoft/"

# ══════════════════════════════════════════════════════════
#  中文表情名 → 真 emoji
#
#  ★ 为什么 Python 这边也要有一份：
#    JS 那份（在 JS_READ 里）管的是**抓取时**把 <img alt> 换成 emoji。
#    这份管的是**读老缓存时**从噪音里捞反应 ——
#    老数据里没有 reactions 字段，只有一句
#    「3 个赞表情符号。」，靠这张表才能还原成 {emoji:'👍', n:3}。
#
#    两边都出现的名字必须一致（'大笑'→😄 之类），
#    改动时记得同步改两处。
# ══════════════════════════════════════════════════════════
EMO_CN: dict[str, str] = {
    #  ── 常用 ──
    "好的": "👍", "赞": "👍", "同意": "👍", "支持": "👍", "顶": "👍",
    "大拇指": "👍", "不行": "👎", "向下": "👎",
    "心": "❤️", "红心": "❤️", "爱心": "❤️", "喜欢": "❤️",
    "心形": "❤️", "心脏": "❤️",
    "笑": "😄", "大笑": "😄", "笑脸": "😄", "呵呵": "😄",
    "微笑": "🙂", "微笑脸": "🙂",
    "哭": "😢", "哭脸": "😢", "难过": "😢", "悲": "😢", "沮丧": "😢",
    "惊讶": "😮", "吃惊": "😮", "哇": "😮",
    "感谢": "🙏", "谢谢": "🙏", "拜托": "🙏", "祈祷": "🙏",
    "鼓掌": "👏", "拍手": "👏", "太棒了": "👏",
    "握手": "🤝", "庆祝": "🎉", "派对": "🎉", "派对脸": "🥳",
    "蛋糕": "🎂", "冰淇淋": "🍦", "披萨": "🍕", "咖啡": "☕",
    "火": "🔥", "火焰": "🔥", "火箭": "🚀",
    "星星": "⭐", "闪光": "✨", "星星眼": "🤩", "彩虹": "🌈",
    "灯泡": "💡", "电灯泡": "💡",
    "对": "✅", "正确": "✅", "对号": "✅",
    "错": "❌", "不对": "❌", "叉号": "❌",
    "警告": "⚠️", "注意": "⚠️",
    "问号": "❓", "重要": "❗", "感叹号": "❗",
    "调皮": "😜", "酷": "😎", "思考": "🤔", "思考脸": "🤔",
    "汗": "😅", "皱眉": "😟", "皱眉脸": "😟",
    "生气": "😠", "困": "😴",
    "加油": "💪", "强壮": "💪", "肌肉": "💪", "举手": "🙋",
    "礼物": "🎁", "眼睛": "👀",
    #  ── 从真实缓存里见过的（反应区用到的）──
    "十二点": "🕛", "凤凰": "🐦", "高压": "🤯", "独角兽头": "🦄",
    "足球": "⚽", "篮球": "🏀", "奖杯": "🏆", "跳舞": "🕺",
    "橙心": "🧡", "黄心": "💛", "绿心": "💚", "蓝心": "💙",
    "紫心": "💜", "黑心": "🖤",
}

#  ★★★ 频道直达链接（实测最优）
#
#  教训：三种写法看着都合理，实际只有第三种一步到位。
#
#     ①  https://teams.cloud.microsoft/l/channel/{id}
#         → 被拦到中转页 dl/launcher/launcher.html（「加入对话」），
#           得再点一下「改用 Web 应用」才能进去（多花约 5 秒）。
#
#     ②  https://teams.cloud.microsoft/l/team/{t}/channel/{c}
#         → 同样被拦，不划算。
#
#     ③  https://teams.cloud.microsoft/_#/l/channel/{id}      ← 用这个
#         → 直接落到频道，9 秒内读到消息，实测选中项正确。
#           那个 ``_#`` 是 Teams 自己的内部路由前缀（就是中转页
#           url= 参数里解出来的形式）。
CHANNEL_URL = HOME_URL + "_#/l/channel/"

#  兼容用：中转页形式（万一将来 _# 失效，可回退到「进中转页再点按钮」）
CHANNEL_URL_FALLBACK = HOME_URL + "l/channel/"

# 单频道常规尝试的滚动保护。达到上限属于部分读取。
DEFAULT_SCROLL_ROUNDS = 40

# 深度归档以实际到达历史边缘或时限为准，轮数仅作为额外保护。
DEEP_SCROLL_ROUNDS = 2048
DEEP_CHANNEL_BUDGET_SEC = 420
DEEP_TOTAL_BUDGET_SEC = 5400

# 日常读取的预算涵盖连接、页面就绪和读取。深度归档有独立预算。
CHANNEL_BUDGET_SEC = 8
TOTAL_BUDGET_SEC = 45
CONNECT_BUDGET_SEC = 10
HISTORY_EVIDENCE = "visible-v1"
CATALOG_BUDGET_SEC = 25
TEAM_CATALOG_BUDGET_SEC = 5


# ══════════════════════════════════════════════════════════
#  JS：公共点击
# ══════════════════════════════════════════════════════════

#  React / Fluent 只认完整的指针事件序列，单发一个 click 会被忽略。
#  必须按 pointerdown → mousedown → pointerup → mouseup → click 走一遍。
#
#  ★★ 每个函数都要**自带**这段逻辑，绝不抽出来挂到 window 上。
#    原因：Teasm/Teams 会做整页导航，一旦页面重载，注入到 window 的
#    东西就没了 —— 后续调用直接报 `CLICK is not defined`。
#    （这是实际踩到的坑，不是理论担心。）
_JS_CLICK_IMPL = r"""
  const __click = (el) => {
    if (!el) return false;
    try { el.scrollIntoView({block: 'center', inline: 'center'}); } catch (e) {}
    const r = el.getBoundingClientRect();
    const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
    const mk = t => new MouseEvent(t, {
      bubbles: true, cancelable: true, view: window, button: 0, buttons: 1,
      clientX: cx, clientY: cy,
    });
    try { el.focus && el.focus(); } catch (e) {}
    for (const t of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
      try { el.dispatchEvent(mk(t)); } catch (e) {}
    }
    return true;
  };
"""

#  独立的点击函数（给外部工具用；内部一律用自包含版本）
JS_CLICK = "(el) => {" + _JS_CLICK_IMPL + "  return __click(el);\n}"

# ══════════════════════════════════════════════════════════
#  JS：状态探测
# ══════════════════════════════════════════════════════════

_JS_TEAM_CARDS = r"""
  // 新版团队卡的组标识和团队名称按钮分别承担身份与导航。
  const __teamCards = () => {
    const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible';
    const label = value => (value || '').replace(/\s+/g, ' ').trim();
    const modern = '[data-tid="teams-grid-view"] [role="group"][aria-describedby~="team-card-aria-description"]';
    const cards = [];
    for (const el of document.querySelectorAll(modern)) {
      const button = el.querySelector('button[data-testid="team-name"]');
      const name = label(button?.innerText || button?.getAttribute('aria-label'));
      const rawId = el.getAttribute('data-tid') || '';
      const id = rawId.replace(/-team-card$/, '');
      if (button && id && name && visible(button)) cards.push({id, name, rawId, el: button, modern: true});
    }
    if (cards.length) return cards;
    for (const el of document.querySelectorAll('[data-tid$="-team-card"]')) {
      const id = (el.getAttribute('data-tid') || '').replace(/-team-card$/, '');
      const title = el.querySelector('[data-tid="team-name"],h2,h3');
      const name = label(title?.innerText || el.getAttribute('aria-label') || el.innerText);
      if (id && visible(el)) cards.push({id, name, el});
    }
    return cards;
  };
"""

JS_STATE = "() => {" + _JS_TEAM_CARDS + r"""
  const single = document.querySelector('#single-team-shown-channels,#single-team-hidden-channels');
  const list = single?.parentElement
    || document.querySelector('[data-tid="channel-list"],[data-tid="team-channel-list"]')
    || document;
  const channels = [...list.querySelectorAll('[data-tid^="channel-list-item-text-"],'
    + '[data-channel-id],a[href*="/l/channel/"]')].filter(el => el.getClientRects().length > 0);
  return {cards: __teamCards().length, chans: channels.length, single: !!single?.getClientRects().length};
}
"""

JS_TEAMS = "() => {" + _JS_TEAM_CARDS + r"""
  return __teamCards().map(({id, name}) => ({id, name}));
}
"""

JS_OPEN_TEAM = "(key) => {" + _JS_TEAM_CARDS + _JS_CLICK_IMPL + r"""
  if (!key) return false;
  const card = __teamCards().find(({id, rawId}) => id === key || rawId === key);
  if (card?.modern) {
    card.el.scrollIntoView({block: 'nearest'});
    card.el.click();
    return true;
  }
  return __click(card?.el);
}
"""

#  回到「所有团队」列表。
#  ★ 实测：直接 goto 同一域名**不会**重置 SPA 状态，
#    真正管用的是点左上角那个「所有团队」按钮。
#  ★ 2026-09-25 实测：新版把字号/位置改了，x < 260 这个门槛太紧，
#    而且按钮文字可能是「所有团队」或「所有 Teams」。放宽到 340。
JS_BACK_TO_TEAMS = "() => {" + _JS_CLICK_IMPL + r"""
  const allTeams = /^(?:(?:查看|返回到)?(?:所有|全部)\s*(?:团队|teams)(?:和频道|与频道)?|see all (?:your )?teams(?: and channels)?|back to all teams|all teams)$/i;
  const found = [...document.querySelectorAll('button,a,[role="button"]')].find(x => {
    return x.getClientRects().length > 0 && !x.closest('[data-tid="message-pane-body"]') &&
      [x.getAttribute('aria-label'), x.innerText].some(label =>
        allTeams.test((label || '').replace(/\s+/g, ' ').trim()));
  });
  if (!found) return {how: 'none', ok: false};
  return {how: 'all-teams-btn', ok: __click(found)};
}"""

JS_CHANNEL_CATALOG = r"""
({action, sidebar, teamId}) => {
  const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
  const clean = text => (text || '').replace(/\s+/g, ' ').trim();
  const singleHeadings = [...document.querySelectorAll(
    '#single-team-shown-channels[role="treeitem"],#single-team-hidden-channels[role="treeitem"]'
  )].filter(visible);
  const singleList = singleHeadings[0]?.parentElement;
  const collapsed = singleHeadings.filter(el => el.getAttribute('aria-expanded') === 'false');
  const channelSelector = '[data-tid^="channel-list-item-text-"], a[href*="/l/channel/"],[data-channel-id]';
  const list = singleList || document.querySelector('[data-tid="channel-list"],[data-tid="team-channel-list"]');
  const main = [...document.querySelectorAll('[data-tid="app-layout-area--main"], main')]
    .find(el => !list || !el.contains(list));
  const panel = [...document.querySelectorAll(
    '[data-tid="all-channels-list"],[data-tid="team-channels-list"],[role="dialog"]'
  )].find(el => visible(el) && (
    el.querySelector('[data-tid^="channel-list-item-text-"], a[href*="/l/channel/"]')
    || /^(查看所有频道|所有频道|全部频道|all channels|see all channels)$/i.test(
      clean(el.getAttribute('aria-label') || el.querySelector('h1,h2,h3')?.innerText))
  ));
  if (action === 'open') {
    if (singleList) {
      for (const heading of collapsed) heading.click();
      return true;
    }
    const controls = [...document.querySelectorAll('button,a,[role="button"]')];
    const trigger = controls.find(el => visible(el) && !el.closest('[data-tid="message-pane-body"]') &&
      /^(查看(?:所有|全部)频道|所有频道|全部频道|see all channels|view all channels|all channels)(?:\s*[（(]?\d+[)）]?)?$/i
        .test(clean(el.getAttribute('aria-label') || el.innerText)));
    if (!trigger) return false;
    trigger.click();
    return true;
  }
  const root = singleList || (!sidebar && (panel || main)) || list
    || document.querySelector('[data-tid="app-layout-area--sub-nav"]') || document;
  const rows = new Map();
  for (const el of root.querySelectorAll(channelSelector)) {
    if (!visible(el) || el.closest('[data-tid="message-pane-body"]')) continue;
    const tid = el.getAttribute('data-tid') || '';
    let id = el.getAttribute('data-channel-id') || (
      tid.startsWith('channel-list-item-text-') ? tid.slice('channel-list-item-text-'.length) : ''
    );
    if (el.matches('a[href]')) {
      const url = new URL(el.href);
      const match = (url.hash || url.pathname).match(/\/l\/channel\/([^/?#]+)/);
      const group = url.searchParams.get('groupId') || new URLSearchParams(url.hash.split('?')[1]).get('groupId');
      const teamsLink = url.protocol === 'https:' &&
        ['teams.cloud.microsoft', 'teams.microsoft.com'].includes(url.hostname);
      // 当前团队卡的 thread id 与频道深链的 groupId 有时采用不同标识体系。
      const comparableGroup = /^19:/i.test(teamId || '') === /^19:/i.test(group || '');
      if (!match || (!teamsLink && url.origin !== location.origin) ||
          (teamId && group && comparableGroup && group.toLowerCase() !== teamId.toLowerCase())) continue;
      try { id = decodeURIComponent(match[1]); } catch { continue; }
    }
    const title = el.querySelector('[data-tid="channel-name"]');
    const name = clean(title?.innerText || el.innerText || el.getAttribute('aria-label'));
    if (id && !/[/?#\s]/.test(id) && name && !rows.has(id)) rows.set(id, {id, name, node: el});
  }
  let scroller = null;
  for (const {node} of rows.values()) {
    let el = node.parentElement;
    while (el && el !== document.body) {
      if (el.clientHeight && el.scrollHeight > el.clientHeight + 3 &&
          /auto|scroll/.test(getComputedStyle(el).overflowY)) {
        scroller = el;
        break;
      }
      if (el === root) break;
      el = el.parentElement;
    }
    if (scroller) break;
  }
  const channels = [...rows.values()].map(({id, name}) => ({id, name}));
  const top = scroller?.scrollTop || 0;
  const end = !scroller || top + scroller.clientHeight >= scroller.scrollHeight - 3;
  if (scroller && action === 'top') scroller.scrollTop = 0;
  if (scroller && action === 'next' && !end) scroller.scrollTop += Math.max(1, scroller.clientHeight * .75);
  const hidden = singleHeadings.find(el => el.id === 'single-team-hidden-channels');
  let hiddenReady = !hidden;
  for (let row = hidden?.nextElementSibling; row && !singleHeadings.includes(row); row = row.nextElementSibling) {
    if ([row, ...row.querySelectorAll(channelSelector)].some(el => el.matches(channelSelector) && visible(el))) {
      hiddenReady = true;
      break;
    }
  }
  const listed = singleList ? !collapsed.length && hiddenReady : root === panel || root === main;
  return {channels, top, end, listed: !sidebar && listed,
    moved: top !== (scroller?.scrollTop || 0)};
}
"""

# ══════════════════════════════════════════════════════════
#  JS：读消息（已实测有效）
# ══════════════════════════════════════════════════════════

JS_READ = r"""
() => {
  const q = (r, t) => r.querySelector(`[data-tid="${t}"]`);
  const pane = q(document, 'message-pane-body');
  if (!pane) return {ok: false, why: 'no-pane'};
  const runway = q(pane, 'channel-pane-runway');
  if (!runway) return {ok: false, why: 'no-runway'};

  //  Teams 的时间戳有好几种写法：
  //     9/2 9:40      本年同月同日
  //     9/11 16:26    同上
  //     昨天 13:34    相对日期
  //     星期五 19:44   本周内
  //     2025/9/2 9:40 完整日期
  const RE_TIME = /(?:^|\s)(\d{1,2}\/\d{1,2}(?:\/\d{2,4})?\s+\d{1,2}:\d{2}(?:\s*[AP]M)?|昨天\s*\d{1,2}:\d{2}|星期[一二三四五六日天]\s*\d{1,2}:\d{2}|\d{4}\/\d{1,2}\/\d{1,2}\s+\d{1,2}:\d{2})\s*(已编辑|正在编辑)?/;

  // ────────────────────────────────────────────────────────────
  //  取文本（保留 emoji）
  //
  //  不用 innerText：Teams 的表情是 <img alt="好的">，
  //  innerText 会把 alt 当文字读出来，连成
  //  「好的 好的 好的」这种谁也看不懂的东西。
  //
  //  这里自己走一遍节点：
  //    · <img> 是表情 → 换真 emoji 字符
  //    · <img> 是别的 → 只留一个空格（不吐 alt）
  //    · 块级元素 → 补换行，段落不粘在一起
  // ────────────────────────────────────────────────────────────

  //  中文 alt → 真 emoji。只列消息里真会出现的常用几个，
  //  查不到就走下面的兜底（alt 本身就是 emoji 字符的情况）。
  const EMO = {
    '好的':'👍','赞':'👍','同意':'👍','支持':'👍','顶':'👍',
    '心':'❤️','红心':'❤️','爱心':'❤️','喜欢':'❤️',
    '笑':'😄','大笑':'😄','笑脸':'🙂','微笑':'🙂','呵呵':'😄',
    '哭':'😢','难过':'😢','悲':'😢',
    '惊讶':'😮','吃惊':'😮','哇':'😮',
    '感谢':'🙏','谢谢':'🙏','拜托':'🙏','祈祷':'🙏',
    '鼓掌':'👏','拍手':'👏','太棒了':'👏',
    '握手':'🤝','庆祝':'🎉','派对':'🎉','蛋糕':'🎂',
    '火':'🔥','火箭':'🚀','星星':'⭐','闪光':'✨',
    '灯泡':'💡','对':'✅','正确':'✅','错':'❌','不对':'❌',
    '警告':'⚠️','注意':'⚠️','问号':'❓','重要':'❗',
    '微笑脸':'🙂','调皮':'😜','酷':'😎','思考':'🤔',
    '汗':'😅','皱眉':'😟','生气':'😠','困':'😴',
    '加油':'💪','强壮':'💪','心脏':'❤️','礼物':'🎁',
    //  ↓↓↓ 从真实缓存里补的（反应区见过的名字）↓↓↓
    '大笑':'😄','微笑':'🙂','爱心':'❤️','电灯泡':'💡',
    '十二点':'🕛','凤凰':'🐦','高压':'🤯','沮丧':'😢',
    '独角兽头':'🦄','足球':'⚽','篮球':'🏀','奖杯':'🏆',
    '火箭':'🚀','火焰':'🔥','星星':'⭐','彩虹':'🌈',
    '鼓掌':'👏','举手':'🙋','肌肉':'💪','眼睛':'👀',
    '思考脸':'🤔','皱眉脸':'😟','哭脸':'😢','笑脸':'😄',
    '咖啡':'☕','披萨':'🍕','蛋糕':'🎂','冰淇淋':'🍦',
    '握手':'🤝','祈祷':'🙏','派对脸':'🥳','星星眼':'🤩',
    '心形':'❤️','红心':'❤️','橙心':'🧡','黄心':'💛',
    '绿心':'💚','蓝心':'💙','紫心':'💜','黑心':'🖤',
    '大拇指':'👍','向下':'👎','好的':'👍','不行':'👎',
    '对号':'✅','叉号':'❌','问号':'❓','感叹号':'❗',
  };

  //  ────────────────────────────────────────────────────────────
  //  反应区（reactions）—— 这是本轮真正要修的
  //
  //  Teams 的反应会长这样（屏幕阅读器文本 + 可见数量）：
  //      <div data-tid="reactions-bar">
  //        <button aria-label="3 个赞表情符号。">
  //          <img alt="赞" src="...emoticons...">
  //          <span class="sr-only">3 个赞表情符号。</span>
  //          <span>3</span>
  //        </button>
  //      </div>
  //
  //  两样东西都会混进正文：隐藏文本「3 个赞表情符号。」和可见的「3」。
  //  所以整块跳过，另外单独读成结构数据。
  //  ────────────────────────────────────────────────────────────

  //  反应容器的特征（data-tid / class 都试）
  const RE_BOX = /reaction|emoticon[-_]?bar|feedback[-_]?(bar|area)|message[-_]?reactions/i;

  //  屏幕阅读器专用元素的特征 —— 这类内容设计上就不该显示给人看
  const RE_SR = /(^|[-_ ])(sr|visually)[-_ ]?(only|hidden)|screen[-_]?reader|hidden[-_]?text|a11y[-_]?hidden/i;

  const isReBox = n => {
    const tid = (n.getAttribute && n.getAttribute('data-tid')) || '';
    const cls = (typeof n.className === 'string' && n.className) || '';
    return RE_BOX.test(tid) || RE_BOX.test(cls);
  };

  const isSrOnly = n => {
    const cls = (typeof n.className === 'string' && n.className) || '';
    if (RE_SR.test(cls)) return true;
    //  aria-hidden 的也是「别读我」
    if (n.getAttribute && n.getAttribute('aria-hidden') === 'true') return true;
    //  内联样式里写死隐藏的（Teams 有时这么干）
    const st = (n.getAttribute && n.getAttribute('style')) || '';
    return /display\s*:\s*none|visibility\s*:\s*hidden/i.test(st);
  };

  //  最后一道：万一结构没猜中，从文本里把这几句洗掉
  //
  //  要删的形态（真实数据里都有）：
  //      「3 个赞表情符号。」
  //      「2 个十二点表情符号。 2」   ← 后面那个裸数字是数量徽章
  //      「1 个大笑表情符号。」
  const cleanJunk = s => s
    //  ① 「N 个X表情符号。」+ 紧跟的裸数字
    .replace(/\d+\s*个\s*[^\s。，,]{0,16}?表情符号\s*[。.]\s*\d*/g, ' ')
    //  ② 只剩「N 个表情符号」的简写形态
    .replace(/\d+\s*个\s*表情符号\s*[。.]?/g, ' ')
    //  ③ 压掉因此产生的多余空格
    .replace(/[ \t]{2,}/g, ' ')
    .replace(/\s+([，,。.！!？?])/g, '$1')
    .trim();

  const BLOCK = /^(P|DIV|BR|LI|TR|H[1-6]|BLOCKQUOTE|PRE|SECTION|ARTICLE)$/;

  const T = el => {
    if (!el) return '';
    let out = '';
    const walk = n => {
      if (n.nodeType === 3) {                        // 文本
        out += n.nodeValue || '';
        return;
      }
      if (n.nodeType !== 1) return;                   // 注释等，忽略

      const tag = n.tagName;

      //  附件区整块跳过（文件名该单独收，不该混进正文）
      const tid = n.getAttribute && n.getAttribute('data-tid');
      if (tid && /attachment|file-card|file-attachment/.test(tid)) return;

      //  反应区整块跳过 —— 那里有「N 个X表情符号。」这种读屏文本，
      //  还有可见的数量徽章，两样都不该混进正文。
      //  （反应单独读成结构数据，见下面 readReactions）
      if (isReBox(n)) return;

      //  屏幕阅读器专用元素跳过
      if (isSrOnly(n)) return;

      if (tag === 'IMG') {
        const src = (n.getAttribute('src') || '').toLowerCase();
        const alt = (n.getAttribute('alt') || '').trim();
        const isEmo = /emoticon|emoji|reaction|\.gif/.test(src)
                   || n.getAttribute('data-tid') === 'emoticon-img'
                   //  Teams 的 emoji CDN 路径里带 /emoticons/
                   || /\/emoticons?\//.test(src);
        if (isEmo) {
          //  ① 先查表
          if (EMO[alt]) { out += EMO[alt]; return; }
          //  ② alt 本身就是 emoji 字符（有些语言版本这样）
          if (alt && !/^[\w\s:：:\u4e00-\u9fa5]{2,}$/.test(alt)) {
            out += alt;
            return;
          }
          //  ③ 认不出就丢掉 —— 显示「好的」比不显示更糟
          return;
        }
        out += ' ';                                   // 普通图片占个位
        return;
      }

      const block = BLOCK.test(tag);
      if (block && out && !out.endsWith('\n')) out += '\n';
      for (const c of n.childNodes) walk(c);
      if (block && out && !out.endsWith('\n')) out += '\n';
    };
    for (const c of el.childNodes) walk(c);
    //  收尾：压掉多余空行 + 洗掉漏网的反应文本
    return cleanJunk(out.replace(/\n{3,}/g, '\n\n'));
  };

  //  ── 把反应读成结构数据 ──
  //  返回 [{emoji:'👍', n:3}, ...]，读不到就是空数组。
  //
  //  做法：在反应容器里找表情图，顺着往上找「带数字的按钮」拿数量。
  //  数量拿不到就按 1 算 —— 至少 emoji 是对的。
  const readReactions = root => {
    const out = [];
    if (!root) return out;

    //  ★ 要找**全部**反应容器，不能找到一个就 break ——
    //    一条消息下面可能挂着好几个（赞、大笑、爱心…各一个），
    //    只读第一个会漏掉后面那些。
    const boxes = [];
    const scan = n => {
      if (n.nodeType !== 1) return;
      if (isReBox(n)) { boxes.push(n); return; }   // 命中就不再往里找
      for (const c of n.children) scan(c);
    };
    scan(root);
    if (!boxes.length) return out;

    boxes.forEach(box => {
      box.querySelectorAll('img').forEach(im => {
        const src = (im.getAttribute('src') || '').toLowerCase();
        const alt = (im.getAttribute('alt') || '').trim();
        const isEmo = /emoticon|emoji/.test(src) || /\/emoticons?\//.test(src);
        if (!isEmo) return;

        const ch = EMO[alt] || (/^\p{Emoji}/u.test(alt) ? alt : '');
        if (!ch) return;

        //  数量：从图片往上找 4 层，看有没有「1-4 位数字」的文本
        let n = 0;
        let up = im;
        for (let k = 0; k < 4 && up; k++) {
          up = up.parentElement;
          if (!up) break;
          //  读屏文本里也带数量：「3 个赞表情符号。」
          const m2 = (up.getAttribute('aria-label') || '')
                       .match(/(\d{1,4})\s*个/);
          if (m2) { n = parseInt(m2[1], 10); break; }
          const txt = (up.innerText || '').replace(/\s+/g, '');
          const m = txt.match(/^(\d{1,4})/);
          if (m) { n = parseInt(m[1], 10); break; }
        }
        out.push({ emoji: ch, n: n || 1 });
      });
    });

    //  同一个表情合并计数
    const merged = [];
    for (const r of out) {
      const hit = merged.find(x => x.emoji === r.emoji);
      if (hit) hit.n += r.n;
      else merged.push({ ...r });
    }
    return merged;
  };

  const hdr = el => {
    if (!el) return {author: '', time: '', edited: ''};
    const t = (el.innerText || '').replace(/\s+/g, ' ').trim();
    const m = t.match(RE_TIME);
    if (!m) return {author: t.replace(/^\d+\s+/, '').trim(), time: '', edited: ''};
    const idx = t.indexOf(m[1]);
    const a = t.slice(0, idx).trim()
                .replace(/^\d+\s+/, '')
                .replace(/^(上次阅读|新帖子|你|回复)\s*/, '').trim();
    return {author: a, time: m[1], edited: m[2] || ''};
  };

  const posts = [];
  const fileViewport = (q(pane, 'channel-pane-viewport') || pane).getBoundingClientRect();
  let pendingFiles = false;
  const explicitPosts = [...runway.querySelectorAll('[data-tid="channel-pane-message"]')]
    .filter(msg => !msg.parentElement.closest('[data-tid="channel-pane-message"]'));
  const candidates = explicitPosts.length ? explicitPosts :
    [...runway.children].filter(box => box.tagName === 'DIV');
  candidates.forEach(msg => {
    if (msg.getAttribute('data-tid') === 'message-tombstone') return;
    const h = hdr(q(msg, 'post-message-subheader'));
    const messageId = (msg.getAttribute('data-mid') || '').trim();

    //  ★ 用 T() 而不是 innerText ——
    //    innerText 会把表情图片的 alt 当文字吐出来
    //    （三个表情拼成「好的 好的 好的」那种）。
    const tEl = msg.querySelector('h1,h2,h3');
    const title = tEl ? T(tEl).trim() : '';
    const paras = [];
    const bodyElement = [...msg.querySelectorAll('[data-tid="message-body"]')]
      .find(el => !el.closest('[data-tid="response-surface"]'));
    (bodyElement || msg).querySelectorAll('p').forEach(p => {
      const t = T(p).replace(/[ \t]+/g, ' ').trim();
      if (t) paras.push(t);
    });
    if (!paras.length && bodyElement) {
      const text = T(bodyElement).trim();
      if (text) paras.push(text);
    }
    if (!title && !paras.length && !h.author && q(msg, 'message-tombstone')) return;
    if (!h.author && !title && !paras.length && !messageId) return;

    const replies = [];
    const rs = q(msg, 'response-surface');
    if (rs) {
      rs.querySelectorAll('[data-tid="reply-message-header"]').forEach((rh, j) => {
        const h2 = hdr(rh);

        //  ── 找「这一条回复」的正文 ──
        //  ★ 早先这里只判断「比作者行长出一截」（+6 个字符），
        //    短回复（一两个字 + 表情）长不出那 6 个字符，
        //    于是一路走到最外层，把**后面别人的回复**也收进来。
        //    实测复现过：R1 的正文里出现了 R2 的作者名和内容。
        //
        //  现在按「不许圈进别的回复」来走：一旦上一层里出现
        //    第二个 reply-message-header，说明再往外就是整个
        //    回复区了，必须停。
        //
        //  Teams 有改版过，两种结构都要照顾：
        //    A. 每条回复有包裹层 —— header 和正文同一个父节点
        //    B. 没有包裹层 —— header 和正文是兄弟节点
        let cont = rh;
        for (let k = 0; k < 4 && cont.parentElement; k++) {
          const up = cont.parentElement;
          if (up.querySelectorAll('[data-tid="reply-message-header"]').length > 1) {
            break;                    // 再往外就不止这一条了
          }
          cont = up;
          if (T(cont).replace(T(rh), '').replace(/\s+/g, '').length) break;
        }

        const pick = n => T(n).replace(/[ \t]+/g, ' ').trim();

        let body = pick(cont);
        body = body.replace(pick(rh), '')
                   .replace(RE_TIME, ' ').replace(/\s+/g, ' ').trim();

        //  结构 B 的兜底：正文其实在 header 的下一个兄弟节点上
        if (!body) {
          const sib = rh.nextElementSibling;
          if (sib && !sib.matches('[data-tid="reply-message-header"]')) {
            body = pick(sib).replace(RE_TIME, ' ')
                            .replace(/\s+/g, ' ').trim();
          }
        }

        replies.push({author: h2.author, time: h2.time,
                      edited: h2.edited, text: body.slice(0, 8000),
                      reactions: readReactions(cont)});
      });
    }

    const attachments = [];
    const wrapper = msg.parentElement;
    const fileScope = wrapper && wrapper !== runway &&
      wrapper.querySelectorAll('[data-tid="channel-pane-message"]').length === 1 ? wrapper : msg;
    const surface = '[data-tid*="file-attachment-grid"],[data-tid="attachment"],' +
      '[data-tid="file-attachment"],[data-tid="attachment-card"],[data-tid="file-card"]';
    const sharepoint = /\.(?:sharepoint\.(?:com|cn)|sharepoint-df\.com)$/i;
    const nameOf = el => (el.getAttribute('download') || el.getAttribute('title') ||
      el.innerText || el.getAttribute('aria-label') || '').trim();
    fileScope.querySelectorAll('a[href]').forEach(link => {
      let url;
      try { url = new URL(link.href, location.href); } catch { return; }
      if (url.protocol !== 'https:') return;
      const sharedFile = /^\/:[bipuvwx]:\//i.test(url.pathname) && sharepoint.test(url.hostname);
      const namedFile = /\.(?:pdf|docx?|xlsx?|pptx?|ppsx?|od[tfsp]|rtf|zip|7z|rar|csv|txt|jpe?g|png|gif|webp|mp4|mp3|mov)$/i
        .test(url.pathname);
      if (link.closest(surface) || sharedFile || namedFile) {
        attachments.push({name: nameOf(link), url: url.href});
      }
    });
    fileScope.querySelectorAll('[data-tid="file-preview-root"] [data-tid^="file-chiclet-"]').forEach(card => {
      // The displayed card keeps multiple file references in its React props.
      // Only read the URL field and only take the exact file shown by this card.
      const name = (card.getAttribute('title') ||
        (card.getAttribute('data-tid') || '').slice('file-chiclet-'.length)).trim();
      if (!name) return;
      const propsKey = Object.keys(card).find(key => key.startsWith('__reactProps$'));
      if (!propsKey) return;
      const files = card[propsKey]?.atpSharepointData;
      if (!Array.isArray(files)) return;
      const urls = new Set();
      for (const entry of files) {
        if (typeof entry?.URL !== 'string' || entry.URL.length > 4096) continue;
        try {
          const url = new URL(entry.URL);
          const file = decodeURIComponent(url.pathname.split('/').at(-1));
          if (url.protocol === 'https:' && !url.search && !url.hash &&
              !url.username && !url.password && !url.port && sharepoint.test(url.hostname) &&
              file.normalize('NFC') === name.normalize('NFC')) urls.add(url.href);
        } catch {}
      }
      if (urls.size === 1) attachments.push({name, url: [...urls][0]});
    });
    fileScope.querySelectorAll(surface).forEach(grid => {
      const priorCount = attachments.length;
      [grid, ...grid.querySelectorAll('[aria-label],[title],[data-file-url]')].forEach(el => {
        const fileUrl = el.getAttribute('data-file-url');
        if (fileUrl) attachments.push({name: nameOf(el), url: fileUrl});
        for(const attr of ['aria-label', 'title']){
          const label = el.getAttribute(attr) || '';
          if(label.includes('https://')) attachments.push({label});
        }
      });
      if (!pendingFiles && attachments.length === priorCount &&
          grid.matches('[data-tid*="file-attachment-grid"]') &&
          grid.querySelector('[data-is-focusable][tabindex]') &&
          !grid.querySelector('[data-tid="file-preview-root"]')) {
        const bounds = grid.getBoundingClientRect();
        pendingFiles = bounds.width > 0 && bounds.height > 0 &&
          bounds.top < fileViewport.bottom && bounds.bottom > fileViewport.top;
      }
    });
    posts.push({
      messageId,
      ...(/^\d{13}$/.test(messageId) ? {timestampMs: Number(messageId)} : {}),
      author: h.author, time: h.time, edited: h.edited,
      title: title, text: paras.join('\n'),
      replies: replies, replyCount: replies.length,
      attachments,
      //  反应（表情 + 数量）。读不到就是空数组。
      reactions: readReactions(msg),
    });
  });

  return {
    ok: true,
    channel: (document.title || '').split('|').map(s => s.trim())[2] || '',
    selectedId: [...document.querySelectorAll('[data-tid^="channel-list-item-text-"]')]
      .find(el => el.getClientRects().length &&
        el.closest('[aria-selected="true"],[aria-current="page"],[aria-current="true"]'))
      ?.getAttribute('data-tid').slice('channel-list-item-text-'.length) || '',
    posts: posts,
    nPosts: posts.length,
    nReplies: posts.reduce((a, b) => a + b.replies.length, 0),
    pendingFiles,
    visible: document.visibilityState === 'visible',
    empty: !!q(pane, 'channel-empty-state'),
    timeline: (""" + teams_scroll.JS_TIMELINE + r""")(pane),
  };
}
"""

# ══════════════════════════════════════════════════════════
#  JS：读附件卡
#
#  ★★ 这一块是**实测踩出来的**，不是照文档写的。
#
#  ① 附件卡是**懒挂载**的。
#     初始 DOM 里只有一个空壳：
#         <div data-slot-name:r2m:="root"></div>
#     光是 scrollIntoView **不够** —— 得让它真的被**绘制**一次，
#     内容才会挂进去。`Page.captureScreenshot` 能强制一次绘制。
#
#  ② 文件名和链接在一起，用**换行**分隔：
#         "EC Roster 9.18.pdf\nhttps://beijing101-my.sharepoint.com/:b:/…"
#     所以取 aria-label / title 整串，Python 侧再拆
#     （见 `sp_download.link_from_label`）。
#
#  ③ 附件网格（`data-tid*="file-attachment-grid"`）**不等于**消息。
#     一个消息可能有多个网格。所以按「消息盒子」分组，逐盒子收集，
#     这样才知道哪个附件属于哪条消息。
# ══════════════════════════════════════════════════════════

#  ① 数一数有多少个还没挂载的网格（决定要不要逼绘制）
JS_ATTACH_COUNT = r"""
() => {
  const pane = document.querySelector('[data-tid="message-pane-body"]');
  if (!pane) return {grids: 0, mounted: 0};
  const grids = pane.querySelectorAll('[data-tid*="file-attachment-grid"]');
  let mounted = 0;
  grids.forEach(g => {
    if (g.querySelector('[aria-label],[title]')) mounted++;
  });
  return {grids: grids.length, mounted: mounted};
}
"""

#  ② 把第 i 个网格滚进视口（逼挂载前先让它可见）
JS_ATTACH_SHOW = r"""
(i) => {
  const pane = document.querySelector('[data-tid="message-pane-body"]');
  if (!pane) return false;
  const g = pane.querySelectorAll('[data-tid*="file-attachment-grid"]')[i];
  if (!g) return false;
  try {
    g.scrollIntoView({block: 'center', inline: 'nearest'});
  } catch (e) {}
  return true;
}
"""

#  ③ 读所有附件。按消息盒子分组，这样能对上「哪个附件属于哪条消息」。
#
#  ★ 只收「像文件名」的东西（含 2~5 位扩展名），
#    不然会把 aria-label 里的说明文字（「3 个文件」之类）也当文件名。
JS_ATTACH = r"""
() => {
  const q = (r, t) => r.querySelector(`[data-tid="${t}"]`);
  const pane = q(document, 'message-pane-body');
  if (!pane) return {ok: false, why: 'no-pane'};
  const runway = q(pane, 'channel-pane-runway');
  if (!runway) return {ok: false, why: 'no-runway'};

  //  「像文件名」：末段是 2~5 位的字母数字扩展名
  const RE_FILE = /\.[A-Za-z0-9]{2,5}(?:$|\s)/;
  //  明显不是文件的（图标名、状态文本）
  const RE_SKIP = /^(image|icon|svg|png_|undefined|null|true|false)/i;

  const collect = root => {
    const out = [];
    const push = v => {
      const s = String(v || '').trim();
      if (!s || s.length > 900) return;
      if (!RE_FILE.test(s)) return;
      if (RE_SKIP.test(s)) return;
      out.push(s);
    };
    root.querySelectorAll('[aria-label],[title],[data-tid]').forEach(c => {
      push(c.getAttribute('aria-label'));
      push(c.getAttribute('title'));
      //  有些版本把文件名放在 data-tid 的尾巴上
      const tid = c.getAttribute('data-tid') || '';
      if (RE_FILE.test(tid)) push(tid);
    });
    return [...new Set(out)];
  };

  const boxes = [];
  let total = 0;
  [...runway.children].forEach((box, idx) => {
    if (box.tagName !== 'DIV') return;
    const msg = q(box, 'channel-pane-message') || box;
    const grids = msg.querySelectorAll('[data-tid*="file-attachment-grid"]');
    if (!grids.length) return;
    const files = [];
    grids.forEach(g => {
      //  网格自己的 aria-label 有时直接写着文件名
      push_grid: {
        const ga = g.getAttribute('aria-label');
        if (ga && RE_FILE.test(ga)) files.push(ga);
      }
      for (const f of collect(g)) {
        if (!files.includes(f)) files.push(f);
      }
    });
    if (files.length) {
      total += files.length;
      boxes.push({idx: idx, n: files.length, files: files});
    }
  });

  return {ok: true, boxes: boxes, nFiles: total,
          nGrids: pane.querySelectorAll(
            '[data-tid*="file-attachment-grid"]').length};
}
"""


def force_paint(page) -> bool:
    """截一张图 —— 目的不是存图，是**逼浏览器绘制**。

    ★ 附件卡是懒挂载的：不绘制，`<div data-slot-name:r2m:="root">`
      就永远是个空壳，读不到文件名。这一下是整条链路的关键。

    失败不算错（有些环境不允许截图），返回 False 让调用方决定要不要重试。
    """
    try:
        page.cdp.send(
            "Page.captureScreenshot",
            {"format": "png", "captureBeyondViewport": False},
            session_id=page.sid, timeout=30,
        )
        return True
    except Exception as e:
        log.debug("逼绘制失败：%s", e)
        return False


def collect_attachments(page, *, tries: int = 5,
                        quiet: bool = False) -> dict:
    """把当前频道里所有附件卡的**文件名 + 链接**读出来。

    返回 ``{ok, items:[{name, url, idx}], nGrids, note?}``。

    ★ 为什么要「滚 → 画 → 读」循环若干次：
      网格是逐批挂载的，一次 `force_paint` 通常只挂出**当前视口**里那几个。
      所以每轮先滚下一个还没挂的格子，再逼绘制，再看总数有没有涨。
      涨了就继续，连续几轮不涨就收工。
    """
    from . import sp_download

    items: list[dict] = []
    seen: set = set()
    n_grids = 0
    stagnant = 0

    for rnd in range(max(1, tries)):
        try:
            cnt = page.eval(JS_ATTACH_COUNT) or {}
        except Exception as e:
            return {"ok": False, "items": [], "nGrids": 0,
                    "note": f"读附件网格失败：{str(e)[:100]}"}

        n_grids = int(cnt.get("grids") or 0)
        mounted = int(cnt.get("mounted") or 0)
        if n_grids <= 0:
            return {"ok": True, "items": [], "nGrids": 0,
                    "note": "这个频道没有附件"}

        #  逐个把没挂的格子滚进视口
        for i in range(n_grids):
            try:
                page.eval(f"({JS_ATTACH_SHOW})({i})")
            except Exception as e:
                #  单个格子没滚成功不致命（后面还会整体再读一次），
                #  但要留下痕迹：否则「附件少了几个」永远查不出原因
                log.debug("第 %d 个附件格滚入视口失败：%s", i, e)
        time.sleep(0.7)
        force_paint(page)
        time.sleep(0.8)

        try:
            d = page.eval(JS_ATTACH) or {}
        except Exception as e:
            return {"ok": False, "items": [], "nGrids": n_grids,
                    "note": f"读附件失败：{str(e)[:100]}"}

        before = len(items)
        for box in d.get("boxes") or []:
            idx = box.get("idx")
            for label in box.get("files") or []:
                got = sp_download.link_from_label(label)
                if not got:
                    continue
                key = (got["url"] or "", got["name"])
                if key in seen:
                    continue
                seen.add(key)
                items.append({"name": got["name"], "url": got["url"],
                              "idx": idx})
        added = len(items) - before
        if not quiet:
            log.info("第 %d 轮：%d 个网格（已挂 %d），收到 %d 个文件",
                     rnd + 1, n_grids, mounted, len(items))

        if added == 0:
            stagnant += 1
            if stagnant >= 2:
                break
        else:
            stagnant = 0

    note = ""
    if n_grids and not items:
        note = (f"有 {n_grids} 个附件网格，但没读出文件名 —— "
                f"附件卡可能一直没挂载（需要画面真的绘制一次）")
    return {"ok": True, "items": items, "nGrids": n_grids, "note": note}


def attach_to_posts(posts: list[dict], items: list[dict]) -> int:
    """把收集到的附件挂到对应的消息上（按 DOM 里的盒子序号对）。

    ★ 为什么要对号：`read_channel` 返回的 posts 与 DOM 里的消息盒子
      是同一个顺序（都来自 runway.children 的遍历），
      所以 `idx` 就能直接当 posts 的下标用。

    返回挂上了几条。
    """
    n = 0
    for it in items:
        i = it.get("idx")
        if not isinstance(i, int) or not (0 <= i < len(posts)):
            continue
        p = posts[i]
        lst = p.setdefault("attachments", [])
        if any(a.get("url") == it.get("url")
               and a.get("name") == it.get("name") for a in lst):
            continue
        lst.append({"name": it.get("name"), "url": it.get("url")})
        n += 1
    return n


# ══════════════════════════════════════════════════════════
#  DJ 序列化助手 / Python 侧工具
# ══════════════════════════════════════════════════════════

def _legacy_msg_key(m: dict) -> str:
    return "|".join((
        (m.get("author") or "").strip(),
        (m.get("time") or "").strip(),
        (m.get("title") or "").strip()[:60],
        (m.get("text") or "").strip()[:80],
    ))


def _msg_key(m: dict) -> str:
    """优先用 Teams 帖子 ID，接收没有 ID 字段的旧归档。"""
    mid = str(m.get("messageId") or "").strip()
    return f"id:{mid}" if mid else _legacy_msg_key(m)


def _read_post_attachments(items: list) -> list[dict]:
    from . import download, sp_download

    by_url = {}
    for item in items:
        label = item.get("label")
        file = sp_download.link_from_label(label) if label else item
        if not file:
            continue
        url = teams.safe_url(file.get("url"))
        if url:
            name = (file.get("name") or "").strip() or download.guess_name(url)
            by_url.setdefault(url, {"url": url, "name": name[:180]})
    return list(by_url.values())


def merge_posts(new: list, old: list) -> list:
    """新数据与旧数据合并：以新为准，旧的补充在后面。

    这样即使某次只抓到部分（虚拟滚动没滚到头），
    历史累积的消息也不会丢。

    ★ 附件要**并集**，不能「新的没有就丢掉旧的」：
      附件只在它那条消息滚进视口时才收得到，
      所以「这次没收到」经常只是没滚到，不代表消息真的没附件了。
      直接以新盖旧 → 上一轮辛苦收到的 PDF 链接会被抹掉。
    """
    items = [m for m in list(new) + list(old) if isinstance(m, dict)]
    aliases: dict[str, set[str]] = {}
    for m in items:
        legacy = _legacy_msg_key(m)
        if m.get("messageId") and legacy.strip("|"):
            aliases.setdefault(legacy, set()).add(_msg_key(m))
    seen: dict = {}
    out: list = []
    for m in items:
        k = _msg_key(m)
        if not k.strip("|"):
            continue
        if not m.get("messageId") and len(aliases.get(k, ())) == 1:
            k = next(iter(aliases[k]))
        if k in seen:
            prev = seen[k]
            atts = {}
            for a in (prev.get("attachments") or []) + (m.get("attachments") or []):
                key = (a.get("url") or a.get("name")) if isinstance(a, dict) else a
                atts.setdefault(key, a)
            prev["attachments"] = list(atts.values())
            if not prev.get("file_text") and m.get("file_text"):
                prev.update(file_text=m["file_text"], file_note=m.get("file_note") or "")
            if len(m.get("replies") or []) > len(prev.get("replies") or []):
                prev.update(replies=m["replies"], replyCount=len(m["replies"]))
            if not prev.get("messageId") and m.get("messageId"):
                prev["messageId"] = m["messageId"]
            if not prev.get("timestampMs") and m.get("timestampMs"):
                prev["timestampMs"] = m["timestampMs"]
            continue
        seen[k] = dict(m)
        out.append(seen[k])
    return out


def _guard(page, quiet: bool = True) -> None:
    """清场：中转页退回、横幅点掉。任何异常都不影响主流程。"""
    try:
        from . import teams_guard
        teams_guard.guard(page, HOME_URL, quiet=quiet)
    except Exception as e:
        log.debug("清场跳过：%s", e)


# ══════════════════════════════════════════════════════════
#  阶段 1：枚举团队 + 频道
# ══════════════════════════════════════════════════════════

def _remaining(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


def _catalog_eval(page, script, deadline):
    remaining = _remaining(deadline)
    return page.eval(script, timeout=min(1.0, remaining)) if remaining and not cancelled() else None


def _catalog_call(page, script, args, deadline):
    remaining = _remaining(deadline)
    return page.call(script, args, timeout=min(1.0, remaining)) if remaining and not cancelled() else None


def _catalog_state(page, condition, deadline):
    while not cancelled() and _remaining(deadline):
        try:
            state = _catalog_eval(page, JS_STATE, deadline) or {}
            if condition(state):
                return True
        except Exception:
            log.debug("Teams 页面正在切换，等待目录出现")
        _CANCEL.wait(min(.18, _remaining(deadline)))
    return False


def _go_home(page, deadline: float) -> bool:
    """优先使用已有团队页，在同一个时限内导航一次作为回退。"""
    def cards(state):
        return state.get("cards", 0) > 0

    try:
        if cards(_catalog_eval(page, JS_STATE, deadline) or {}):
            return True
        back = _catalog_eval(page, JS_BACK_TO_TEAMS, deadline) or {}
        if back.get("ok") and _catalog_state(page, cards, min(deadline, time.monotonic() + 1.2)):
            return True
        if cancelled() or not _remaining(deadline):
            return False
        page.goto(HOME_URL, wait_until="none", timeout=max(1, int(_remaining(deadline) * 1000)))
    except Exception:
        log.debug("未能导航到 Teams 团队目录", exc_info=True)
    return _catalog_state(page, cards, deadline)


def _scan_channel_list(page, team_id: str, *, sidebar: bool, deadline: float) -> tuple[list[dict], bool]:
    """边滚边收集，兼容只渲染当前视口的频道列表。"""
    args = {"teamId": team_id, "sidebar": sidebar}
    first = _catalog_call(page, JS_CHANNEL_CATALOG, {**args, "action": "top"}, deadline) or {}
    if first.get("moved"):
        _CANCEL.wait(min(.2, _remaining(deadline)))
    if not sidebar and not first.get("listed"):
        return [], False
    found = {}
    for _ in range(80):
        if cancelled() or not _remaining(deadline):
            break
        state = _catalog_call(page, JS_CHANNEL_CATALOG, {**args, "action": "next"}, deadline) or {}
        if not sidebar and not state.get("listed"):
            break
        for channel in state.get("channels") or []:
            found[channel["id"]] = channel
        if state.get("end"):
            return list(found.values()), True
        if not state.get("moved"):
            break
        _CANCEL.wait(min(.2, _remaining(deadline)))
    return list(found.values()), False


def _team_channel_catalog(page, team_id: str, deadline: float) -> tuple[list[dict], str]:
    """在同一个时限内读取侧栏和只读「查看所有频道」。"""
    sidebar_deadline = min(deadline, time.monotonic() + 1)
    shown, sidebar_complete = _scan_channel_list(page, team_id, sidebar=True, deadline=sidebar_deadline)
    action = {"action": "open", "teamId": team_id}
    if not _catalog_call(page, JS_CHANNEL_CATALOG, action, deadline):
        return shown, "shown" if sidebar_complete else "partial"
    while not cancelled() and _remaining(deadline):
        state = _catalog_call(page, JS_CHANNEL_CATALOG, {"action": "read", "teamId": team_id}, deadline) or {}
        if state.get("listed") and state.get("channels"):
            listed, complete = _scan_channel_list(page, team_id, sidebar=False, deadline=deadline)
            merged = {c["id"]: c for c in shown + listed}
            return list(merged.values()), "all" if complete else "partial"
        _CANCEL.wait(min(.18, _remaining(deadline)))
    return shown, "partial"


def enum_teams_and_channels(page, progress, deadline: float, previous: list[dict]) -> list[dict]:
    """按总时限读取团队，优先补上次未完成的清单。"""
    if not _go_home(page, min(deadline, time.monotonic() + TEAM_CATALOG_BUDGET_SEC)):
        return []
    teams = _catalog_eval(page, JS_TEAMS, deadline) or []
    groups = [{"id": team.get("id") or "", "name": (team.get("name") or "").strip(),
               "channels": [], "catalog": "pending"} for team in teams]
    prior = {_team_key(team): team for team in previous}
    ordered = sorted(groups, key=lambda team: prior.get(_team_key(team), {}).get("catalogCheckedAt") or "")
    for i, group in enumerate(ordered, 1):
        if cancelled() or not _remaining(deadline):
            break
        progress(f"正在读取团队目录 {i}/{len(groups)}")
        budget = min(deadline, time.monotonic() + TEAM_CATALOG_BUDGET_SEC)
        team_id = group["id"]
        try:
            if (_go_home(page, budget) and _catalog_call(page, JS_OPEN_TEAM, team_id, budget)
                and _catalog_state(page, lambda state: not state.get("cards") and
                                   (state.get("single") or state.get("chans", 0) > 0),
                                   min(budget, time.monotonic() + 2))):
                if not group["name"]:
                    group["name"] = _read_team_name(page, budget)
                channels, catalog = _team_channel_catalog(page, team_id, budget)
                if channels:
                    group.update(channels=channels, catalog=catalog)
        except Exception:
            log.debug("读取团队频道失败", exc_info=True)
        if not cancelled():
            group["catalogCheckedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
        if not group["channels"]:
            group["error"] = "未能确认频道清单"
    return groups


def _read_team_name(page, deadline: float) -> str:
    """在团队页从专属标题读取团队名。"""
    js = """() => {
      const header = document.querySelector('[data-tid="channel-list-pane-header"]');
      const title = header?.querySelector('[data-tid="team-name"],h1,h2,h3')
                    || document.querySelector('[data-tid="team-channel-list"] h2');
      return (title?.innerText || '').trim();
    }"""
    try:
        return str(_catalog_eval(page, js, deadline) or "").strip()
    except Exception:
        return ""

# ══════════════════════════════════════════════════════════
#  阶段 2：按频道 ID 抓消息
# ══════════════════════════════════════════════════════════

_JS_CHANNEL_STATE = r"""
() => {
  const marker = '[data-tid^="channel-list-item-text-"]';
  const item = [...document.querySelectorAll(marker + ',[data-channel-id]')]
    .find(el => el.getClientRects().length &&
      el.closest('[aria-selected="true"],[aria-current="page"],[aria-current="true"]'));
  const label = item?.matches(marker) ? item : item?.querySelector(marker);
  const route = (location.hash || location.pathname).match(/\/l\/channel\/([^/?#]+)/);
  const host = location.hostname.toLowerCase();
  const pane = document.querySelector('[data-tid="message-pane-body"]');
  return {
    selected: (label?.innerText || '').trim(),
    selectedId: item?.getAttribute('data-channel-id') ||
      label?.getAttribute('data-tid')?.slice('channel-list-item-text-'.length) || '',
    routeChannel: route?.[1] || '',
    launcher: location.pathname.includes('/launcher') || !!document.getElementById('openTeamsClientInBrowser'),
    auth: ['login.microsoftonline.com','login.live.com','login.microsoft.com'].includes(host) ||
      host.startsWith('adfs.') || location.pathname.includes('/oauth2/'),
    reauth: !!document.querySelector('[data-tid^="banner-notification-action-auth-banner-"]')?.getClientRects().length,
    visible: document.visibilityState === 'visible',
    pane: !!pane,
    msgs: pane?.querySelectorAll('[data-tid="channel-pane-runway"] [data-tid="channel-pane-message"]').length || 0,
    empty: !!document.querySelector('[data-tid="channel-empty-state"]'),
  };
}
"""


def _ensure_teams_ready(page, say, allow_visible: bool = True, *,
                        deadline: float | None = None, allow_catalog: bool = False) -> str:
    """检查当前标签的应用外壳。遇到交互式登录时释放收取任务。"""
    from . import teams_reader

    started = time.monotonic()
    expires = min(started + 10.0, deadline) if deadline is not None else started + 10.0
    if cancelled():
        return "unavailable"
    say("正在检查 Teams 会话…")
    result = teams_reader.wait_teams_ready(
        page=page, deadline=expires, quiet=True, stop=_CANCEL.wait,
    )
    state = result["state"]
    if state in {"sign-in", "reauth"} and not cancelled():
        if allow_visible and not allow_catalog:
            teams_reader.activate_page(page, deadline=min(expires, time.monotonic() + .8))
        say("Teams 需要登录，请点左栏「打开」，登录后再更新")
    log.info("Teams 会话检查耗时 %.2f 秒，状态=%s", time.monotonic() - started, state)
    return state


def _wrong_channel(state: dict, channel_id: str) -> bool:
    selected = state.get("selectedId") or state.get("routeChannel")
    return bool(selected and unquote(selected) != unquote(channel_id))


def _wait_for_channel(page, tries: int | None = None, gap: float = .3, *,
                      deadline: float | None = None, channel_id: str = "",
                      allow_launcher: bool = True, require_selected: bool = False, stop=None) -> dict:
    """等消息区、空频道或需处理的登录／中转页，共享调用方时限。"""
    from . import teams_reader

    if deadline is None:
        deadline = time.monotonic() + (tries or 14) * gap
    last = {}
    wrong_since = None
    while (remaining := deadline - time.monotonic()) > 0:
        if stop and stop(0):
            break
        try:
            last = page.eval(_JS_CHANNEL_STATE, timeout=min(.85, remaining)) or {}
        except Exception:
            last = {}
        if last.get("reauth"):
            return {**last, "need_login": True}
        content = last.get("msgs") or last.get("empty")
        if content and (not require_selected or last.get("selectedId")):
            if not channel_id or not _wrong_channel(last, channel_id):
                return last
            wrong_since = wrong_since or time.monotonic()
            # SPA 换频道会短暂保留上一频道的 DOM，给它一次更新机会。
            if not require_selected and time.monotonic() - wrong_since >= .6:
                return last
        else:
            wrong_since = None
        if last.get("launcher") and allow_launcher:
            return last
        if last.get("auth") and teams_reader.session_state(page, deadline=deadline) == "sign-in":
            return {**last, "need_login": True}
        delay = min(gap, max(0, deadline - time.monotonic()))
        if stop:
            if stop(delay):
                break
        else:
            time.sleep(delay)
    return last


_JS_CLICK_CHANNEL = r"""
({key, teamId, openedTeam}) => {
  const tree = document.querySelector('#single-team-shown-channels') ||
               document.querySelector('#single-team-hidden-channels');
  const grid = document.querySelector('[data-tid="teams-grid-view"] [data-testid="team-name"]');
  if (!tree && !grid && !location.pathname.startsWith('/v2/')) return 'legacy';
  const row = [...(tree?.parentElement.querySelectorAll('[data-tid^="channel-list-item-text-"]') || [])]
    .find(el => el.getAttribute('data-tid') === 'channel-list-item-text-' + key &&
                el.getClientRects().length)
    ?.closest('a[role="treeitem"]');
  if (row) {
    if (row.getAttribute('aria-selected') !== 'true') row.click();
    return 'opened';
  }
  const hidden = document.querySelector('#single-team-hidden-channels[aria-expanded="false"]');
  const teamMenu = grid ? null : document.querySelector('button[data-tid^="team-context-menu-more-button-"]');
  const currentTeam = teamMenu?.getAttribute('data-tid').slice('team-context-menu-more-button-'.length);
  if (hidden?.getClientRects().length && (openedTeam || !teamId || currentTeam === teamId)) {
    hidden.click();
    return 'expanded';
  }
  return 'missing';
}
"""


def _open_channel_in_sidebar(page, channel_id, team_id, deadline):
    """按精确频道 ID 使用 Teams 当前导航。旧表面仍可使用频道链接。"""
    def click(opened_team=False):
        remaining = _remaining(deadline)
        if cancelled() or not remaining:
            return None
        target = {"key": channel_id, "teamId": team_id, "openedTeam": opened_team}
        try:
            return page.call(_JS_CLICK_CHANNEL, target, timeout=min(2.2, remaining))
        except Exception:
            return "transition"

    state = click()
    initial_wait = min(deadline, time.monotonic() + 2)
    while state == "transition" and not cancelled() and _remaining(initial_wait):
        _CANCEL.wait(min(.18, _remaining(initial_wait)))
        state = click()
    if state == "legacy" or not state:
        return None
    if state == "opened":
        return True

    if state != "expanded":
        if not team_id or not _go_home(page, min(deadline, time.monotonic() + 3)):
            return False
        remaining = _remaining(deadline)
        if cancelled() or not remaining:
            return False
        try:
            if not page.call(JS_OPEN_TEAM, team_id, timeout=min(2.2, remaining)):
                return False
        except Exception:
            # 真实点击可能在已经导航之后失去当前页面上下文，由下方频道 ID 确认结果。
            log.debug("等待团队切换后的频道侧栏")
    while not cancelled() and _remaining(deadline):
        if click(opened_team=True) == "opened":
            return True
        _CANCEL.wait(min(.15, _remaining(deadline)))
    return False


_HISTORY_BUSY_LIMIT_SEC = 12


def read_channel(page, channel_id: str,
                 scroll_rounds: int = DEFAULT_SCROLL_ROUNDS,
                 budget_sec: int = CHANNEL_BUDGET_SEC,
                 known: set | None = None,
                 deep: bool = False, *, deadline: float | None = None,
                 team_id: str = "", progress=None, checkpoint=None) -> dict:
    """在组件的 Teams 标签里读取历史，包括后台窗口中的网页。"""
    expires = time.monotonic() + budget_sec
    if deadline is not None:
        expires = min(expires, deadline)
    emulated = False
    try:
        timeout = min(.6, _remaining(expires))
        if timeout and not cancelled() and page.eval("document.visibilityState", timeout=timeout) == "hidden":
            page.cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True},
                          session_id=page.sid, timeout=min(1.0, _remaining(expires)))
            emulated = True
    except Exception:
        log.debug("Teams 标签暂时不能保持可读状态")
    try:
        return _read_channel(page, channel_id, scroll_rounds, budget_sec, known, deep,
                             deadline=expires, team_id=team_id, progress=progress, checkpoint=checkpoint)
    finally:
        if emulated:
            try:
                page.cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": False},
                              session_id=page.sid, timeout=.5)
            except Exception:
                log.debug("Teams 浏览器连接已结束")


def _read_channel(page, channel_id, scroll_rounds, budget_sec, known, deep, *,
                  deadline, team_id, progress, checkpoint) -> dict:
    """按频道 ID 定向读取一次。新版 Teams 使用团队内的侧栏入口。"""
    from . import teams_guard

    started = time.monotonic()
    expires = min(started + budget_sec, deadline) if deadline is not None else started + budget_sec
    readiness = min(expires, started + (12.0 if deep else 7.0))

    def failed(reason: str, *, retryable: bool = True, need_login: bool = False) -> dict:
        return {"ok": False, "reason": reason, "retryable": retryable, "need_login": need_login,
                "posts": [], "nPosts": 0, "nReplies": 0,
                "historyComplete": False, "historyLimited": True, "historyStop": "unavailable"}

    def navigate(prefix: str) -> None:
        remaining = min(2.5, readiness - time.monotonic())
        if remaining <= 0:
            raise TimeoutError("频道导航超过时限")
        page.goto(prefix + channel_id, wait_until="none", timeout=max(1, int(remaining * 1000)))

    if cancelled():
        return failed("已停止读取", retryable=False)
    try:
        opened = _open_channel_in_sidebar(page, channel_id, team_id, readiness)
        if opened is None:
            navigate(CHANNEL_URL)
        elif not opened:
            return failed("未在 Teams 团队内找到这个频道")
    except Exception:
        return failed("暂时无法打开 Teams 频道")

    st = _wait_for_channel(page, deadline=readiness, channel_id=channel_id,
                           require_selected=opened is True, stop=_CANCEL.wait)
    if st.get("launcher") and not cancelled():
        if not teams_guard.recover_from_launcher(page, quiet=True, deadline=readiness,
                                                 fallback_home=False):
            try:
                navigate(CHANNEL_URL_FALLBACK)
            except Exception:
                return failed("Teams 频道暂时停在中转页")
        st = _wait_for_channel(page, deadline=readiness, channel_id=channel_id,
                               allow_launcher=False, stop=_CANCEL.wait)

    if cancelled():
        return failed("已停止读取", retryable=False)
    if st.get("need_login"):
        return failed("Teams 需要登录，请点左栏「打开」，登录后再更新",
                      retryable=False, need_login=True)
    if opened is True and not st.get("selectedId"):
        return failed("Teams 未确认已选中该频道")
    if _wrong_channel(st, channel_id):
        return failed("页面仍停在另一个频道")
    if st.get("visible") is False:
        return failed("Teams 标签在后台，网页未加载可核对的频道历史")
    if st.get("empty"):
        return {"ok": True, "posts": [], "nPosts": 0, "nReplies": 0, "empty": True,
                "channel": st.get("selected", ""), "historyComplete": True,
                "historyLimited": False, "historyStop": "start"}
    if not st.get("msgs"):
        return failed("频道消息区未在时限内就绪")

    posts: dict[str, dict] = {}
    stop = "round-limit"
    last_notice = started
    last_count = 0
    latest = False
    latest_attempts = 0
    newest_on_top = False
    stable_top = None
    stable_since = 0.0
    top_samples = 0
    previous_screen = None
    parked = 0
    attachment_sample = None
    busy_screen = None
    busy_since = 0.0
    adaptive = True
    expected_overlap = None
    for round_index in range(max(1, scroll_rounds)):
        timeout = min(1.5, expires - time.monotonic())
        if cancelled():
            stop = "cancelled"
            break
        if timeout <= 0:
            stop = "deadline"
            break
        try:
            data = page.eval(JS_READ, timeout=timeout) or {}
        except Exception:
            data = {}
        if not data.get("ok"):
            stop = "read-error"
            break
        if opened is True and unquote(data.get("selectedId") or "") != unquote(channel_id):
            stop = "channel-changed"
            break
        if data.get("visible") is False:
            stop = "background-tab"
            break

        timeline = data.get("timeline") or {}
        position = timeline.get("position")
        extent = timeline.get("extent")
        direction = timeline.get("newestOnTop")
        if not latest and direction is not None:
            newest_on_top = direction
        at_latest = position is None or extent is None or (
            abs(position) <= 2 if newest_on_top else position >= extent - 2
        )
        # 同一个 Teams 标签会保留上次的滚动位置。先回到最新端，保证这次扫描不漏新帖。
        if not latest and not at_latest:
            if latest_attempts >= 3:
                stop = "latest-unconfirmed"
                break
            if not latest_attempts:
                teams_scroll.go_latest(page, expires, newest_on_top=newest_on_top)
            else:
                delta = -max(1, int(position + 24)) if newest_on_top else max(1, int(extent - position + 24))
                if not teams_scroll.go_latest(page, expires, newest_on_top=newest_on_top):
                    teams_scroll.wheel_page(page, dy=delta, deadline=expires)
            latest_attempts += 1
            if _CANCEL.wait(min(.4, max(0.0, expires - time.monotonic()))):
                stop = "cancelled"
                break
            continue
        latest = True

        viewport_posts = data.get("posts") or []
        if data.get("pendingFiles") and attachment_sample != position:
            attachment_sample = position
            if not _CANCEL.wait(min(.65, max(0.0, expires - time.monotonic()))):
                try:
                    timeout = min(1.0, expires - time.monotonic())
                    refreshed = page.eval(JS_READ, timeout=timeout) if timeout > 0 else None
                except Exception:
                    refreshed = None
                if refreshed and refreshed.get("ok") and (
                    opened is not True or unquote(refreshed.get("selectedId") or "") == unquote(channel_id)
                ):
                    viewport_posts += refreshed.get("posts") or []
        elif not data.get("pendingFiles"):
            attachment_sample = None

        screen: list[str] = []
        sampled_ids = set()
        for message in viewport_posts:
            key = _msg_key(message)
            if not key.strip("|"):
                continue
            screen.append(key)
            if message.get("messageId"):
                sampled_ids.add(message["messageId"])
            message["attachments"] = _read_post_attachments(message.get("attachments") or [])
            if key in posts:
                posts[key] = merge_posts([message], [posts[key]])[0]
            else:
                posts[key] = message

        busy = bool(timeline.get("busy"))
        if expected_overlap is not None and not busy:
            if not expected_overlap.intersection(sampled_ids):
                # 跳步后的列表未保留可验证的重叠。退回常规读取以消除可能跳过的区间。
                expected_overlap = None
                adaptive = False
                latest, latest_attempts = False, 0
                stable_top, top_samples = None, 0
                previous_screen, parked = None, 0
                stop = "overlap-unverified"
                continue
            expected_overlap = None
        if not busy and expected_overlap is None and not deep and known and screen and all(key in known for key in screen):
            stop = "overlap"
            break

        now = time.monotonic()
        if (progress or checkpoint) and len(posts) > last_count and (not last_count or now - last_notice >= 3):
            if checkpoint:
                checkpoint(list(posts.values()))
            if progress:
                progress(len(posts))
            last_count, last_notice = len(posts), now

        at_top = position is not None and (
            position >= extent - 2 if newest_on_top else abs(position) <= 2
        )
        signature = (frozenset(screen), extent, round(position) if position is not None else None)
        if busy:
            if busy_screen != signature:
                busy_screen, busy_since = signature, now
            elif now - busy_since >= _HISTORY_BUSY_LIMIT_SEC:
                stop = "loading-stalled"
                break
        else:
            busy_screen = None

        if at_top and not busy and screen:
            if signature != stable_top:
                stable_top, stable_since, top_samples = signature, now, 1
            else:
                top_samples += 1
            if top_samples >= 4 and now - stable_since >= 2.5:
                stop = "start"
                break
        else:
            stable_top, top_samples = None, 0

        if not at_top and not busy and signature == previous_screen:
            parked += 1
            if parked >= 4:
                stop = "scroll-blocked"
                break
        else:
            parked = 0
        previous_screen = signature

        if round_index + 1 >= max(1, scroll_rounds):
            break
        if cancelled():
            stop = "cancelled"
            break
        if not busy:
            move = teams_scroll.toward_older(page, expires, newest_on_top=newest_on_top,
                                             sampled_ids=sampled_ids if adaptive else ())
            if not move:
                stop = "scroll-blocked" if time.monotonic() < expires else "deadline"
                break
            if isinstance(move, dict) and (move.get("anchor") or move.get("jumped")):
                expected_overlap = sampled_ids
        if _CANCEL.wait(min(.85 if deep else .65, max(0.0, expires - time.monotonic()))):
            stop = "cancelled"
            break

    if not posts and stop == "background-tab":
        return failed("Teams 标签在后台，网页未加载可核对的频道历史")
    if not posts:
        return {**failed("频道消息区暂时没有可读帖子", retryable=not cancelled()), "historyStop": stop}
    messages = list(posts.values()) if newest_on_top else list(reversed(posts.values()))
    if all(m.get("timestampMs") for m in messages):
        messages.sort(key=lambda m: m["timestampMs"], reverse=True)
    return {"ok": True, "posts": messages, "nPosts": len(messages),
            "nReplies": sum(m.get("replyCount", 0) for m in messages),
            "channel": st.get("selected", ""),
            "historyComplete": stop == "start",
            "historyLimited": stop not in {"start", "overlap"}, "historyStop": stop}


# ══════════════════════════════════════════════════════════
#  对外主入口
# ══════════════════════════════════════════════════════════

def _acquire_crawl_page(progress, deadline, *, allow_catalog=False):
    from . import teams_reader

    page = teams_reader._get_page(deadline=deadline)
    if cancelled():
        return None, {"ok": True, "cancelled": True}
    if page is None:
        return None, {"ok": False, "retryable_connect": True,
                      "reason": "Teams 浏览器连接超时，本地归档仍可查看"}
    state = _ensure_teams_ready(page, progress, deadline=deadline, allow_catalog=allow_catalog)
    if cancelled():
        return None, {"ok": True, "cancelled": True}
    if state == "ready" or (allow_catalog and state == "reauth"):
        return page, None
    if state in {"sign-in", "reauth"}:
        return None, {"ok": False, "need_login": True,
                      "reason": "Teams 需要登录，请点左栏「打开」，登录后再更新"}
    return None, {"ok": False, "retryable_connect": True,
                  "reason": "Teams 页面未在时限内就绪，本地归档仍可查看"}


def _has_complete_history(channel: dict) -> bool:
    return bool(channel.get("historyComplete") and channel.get("historyEvidence") == HISTORY_EVIDENCE)


def _channel_work(teams: list[dict], previous: list[dict]) -> list:
    """保留团队、频道和旧归档的对应关系，优先处理尚未完整归档的频道。"""
    old = {(_team_key(team), _channel_key(channel)): channel
           for team in previous for channel in team.get("channels") or []}
    work = []
    for team in teams:
        for channel in team["channels"]:
            if channel.get("id"):
                prev = old.get((_team_key(team), _channel_key(channel)), {})
                work.append((team, channel, prev))
    return sorted(work, key=lambda item: (_has_complete_history(item[2]),
                                         item[2].get("attemptedAt") or item[2].get("checkedAt") or ""))


def _history_limits(previous: dict, rounds: int) -> tuple[int, int]:
    """按已留存的尝试预算继续归档，兼容更新前已有大量帖子的部分记录。"""
    seconds = previous.get("historyBudgetSec")
    steps = previous.get("historyBudgetRounds")
    if not isinstance(seconds, int) or seconds < DEEP_CHANNEL_BUDGET_SEC:
        seconds = DEEP_CHANNEL_BUDGET_SEC
        if previous.get("historyStop") in {"in-progress", "deadline", "read-error", "round-limit"}:
            posts = previous.get("posts")
            if isinstance(posts, list):
                seconds = max(seconds, len(posts) * 2)
    steps = steps if isinstance(steps, int) and steps >= DEEP_SCROLL_ROUNDS else DEEP_SCROLL_ROUNDS
    factor = 2 if previous.get("historyBudgetHit") is True else 1
    return (min(seconds * factor, DEEP_TOTAL_BUDGET_SEC),
            min(max(rounds, steps * factor), DEEP_SCROLL_ROUNDS * 16))


def _attempt_channel(page, team, channel, previous, rounds, deep, deadline, incremental,
                     progress=None, checkpoint=None, *, history_limits=None, scoped_deadline=False):
    started = time.monotonic()
    remaining = max(0.0, deadline - started)
    seconds = CHANNEL_BUDGET_SEC
    if deep:
        seconds, rounds = history_limits or _history_limits(previous, rounds)
        channel.update(historyBudgetSec=seconds, historyBudgetRounds=rounds, historyBudgetHit=False)
    budget = min(seconds, remaining)
    posts = previous.get("posts") or []
    known = {_msg_key(post) for post in posts} if incremental and _has_complete_history(previous) else None
    team_id = team.get("id") or _team_name(team)
    result = read_channel(page, channel["id"], scroll_rounds=rounds,
                          budget_sec=budget, known=known or None, deep=deep, deadline=deadline,
                          team_id=team_id, progress=progress, checkpoint=checkpoint)
    if deep and result.get("historyStop") == "read-error" and time.monotonic() >= started + budget - .05:
        # 最后一轮 CDP 请求也受时限约束。到时中断求值属于用完预算。
        result["historyStop"] = "deadline"
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    if not cancelled():
        channel["attemptedAt"] = now
    if result.get("ok"):
        _store_channel_result(channel, result, previous)
    elif not cancelled():
        channel.update(previous, error=result.get("reason") or "读取失败", stale=bool(posts),
                       attemptedAt=now)
    if deep:
        stop = result.get("historyStop") or ""
        reached_limit = not cancelled() and (
            stop == "round-limit" or stop == "deadline" and (scoped_deadline or remaining >= seconds)
        )
        if _has_complete_history(channel):
            reached_limit = False
            channel.update(historyBudgetSec=DEEP_CHANNEL_BUDGET_SEC,
                           historyBudgetRounds=DEEP_SCROLL_ROUNDS, historyBudgetHit=False)
        else:
            channel.update(historyBudgetSec=seconds, historyBudgetRounds=rounds, historyBudgetHit=reached_limit)
        result["historyBudgetHit"] = reached_limit
    return result


def crawl_all(scroll_rounds: int = DEFAULT_SCROLL_ROUNDS,
              total_budget: int = TOTAL_BUDGET_SEC,
              progress=None, keep_posts: bool = True,
              incremental: bool | None = None,
              deep: bool = False, reset_cancel: bool = True,
              catalog_only: bool = False, phase=None, publish_catalog=None,
              publish_channel=None, priority=None) -> dict:
    """快路径复用目录。首次读取先发布目录，再用剩余预算收帖子。"""
    from . import teams_reader

    if deep:
        scroll_rounds = max(scroll_rounds, DEEP_SCROLL_ROUNDS)
        total_budget = max(total_budget, DEEP_TOTAL_BUDGET_SEC)
    if incremental is None:
        incremental = bool(getattr(config, "TEAMS_INCREMENTAL", True))

    def say(message):
        log.info("%s", message)
        if progress:
            progress(message)

    def start(name, label, deadline):
        if phase:
            phase(name, deadline)
        say(label)

    if reset_cancel:
        clear_cancel()
    started = time.monotonic()
    deadline = started + total_budget
    previous = load()
    old_teams = previous.get("teams") or []
    cached = any(c.get("id") for t in old_teams for c in t.get("channels") or [])
    connect_until = min(deadline, started + CONNECT_BUDGET_SEC)
    start("connect", "正在连接 Teams…", connect_until)
    page, error = _acquire_crawl_page(say, connect_until, allow_catalog=catalog_only)
    log.info("Teams 连接阶段结束，耗时 %.2f 秒，已就绪=%s", time.monotonic() - started, bool(page))
    if error:
        return error

    catalog_at = previous.get("catalogAt") or ""
    catalog_partial = bool(previous.get("catalogPartial")) if catalog_at else True
    if catalog_only or not cached:
        catalog_started = time.monotonic()
        catalog_until = min(deadline, catalog_started + CATALOG_BUDGET_SEC)
        start("catalog", "正在读取团队与频道目录…", catalog_until)
        teams = enum_teams_and_channels(page, say, catalog_until, old_teams)
        log.info("Teams 目录阶段结束，耗时 %.2f 秒，已见 %d 个团队",
                 time.monotonic() - catalog_started, len(teams))
        if not teams:
            return {"ok": cancelled(), "cancelled": cancelled(),
                    "reason": "团队目录未在时限内出现，本地归档仍可查看"}
        catalog_at = time.strftime("%Y-%m-%d %H:%M:%S")
        catalog_partial = cancelled() or any(t.get("catalog") != "all" for t in teams)
        catalog = {**previous, "ok": True, "teams": teams, "cancelled": cancelled(),
                   "catalogAt": catalog_at, "catalogPartial": catalog_partial,
                   "nChannels": sum(len(t["channels"]) for t in teams)}
        if catalog_only:
            if not cancelled() and teams_reader.session_state(
                page, deadline=time.monotonic() + .5
            ) == "reauth":
                catalog.update(need_login=True, reason="Teams 要求重新登录。点左栏「打开」后，使用网页上的「登录」")
            return catalog
        if publish_catalog and not publish_catalog(catalog):
            return {"ok": False, "reason": "未能保存 Teams 缓存"}
    else:
        # 拷贝目录身份，避免旧帖子状态被当作本次读取结果。
        teams = [dict(t, channels=[{"id": c.get("id"), "name": c.get("name")}
                                   for c in t.get("channels") or []]) for t in old_teams]

    work = _channel_work(teams, old_teams)
    if deep:
        pending = [item for item in work if not _has_complete_history(item[2])]
        if pending:
            work = pending
    posts_started = time.monotonic()
    total = len(work)
    source = "本地目录" if cached else "刚读取的目录"
    start("posts", f"从{source}读取 {total} 个频道的帖子…", None if deep else deadline)
    failed = []
    need_login = False
    done = 0
    attempted = []

    def attempt(item, label):
        team, channel, old_channel = item
        say(label)
        checkpoint = _partial_channel_saver(team, channel, old_channel, publish_channel) if deep else None
        result = _attempt_channel(
            page, team, channel, old_channel, scroll_rounds, deep, deadline, bool(incremental),
            progress=(lambda count: progress(f"{label} · 已读 {count} 条帖子")) if progress else None,
            checkpoint=checkpoint,
        )
        if publish_channel and (result.get("ok") or not cancelled()) and not publish_channel(team, channel):
            return None
        return result

    while work and not cancelled() and _remaining(deadline):
        target = priority() if priority else None
        index = next((i for i, (t, c, _) in enumerate(work)
                      if (_team_key(t), _channel_key(c)) == target), 0)
        item = work.pop(index)
        attempted.append(item)
        label = f"正在{'归档' if deep else '读取'}频道 {done + 1}/{total}"
        result = attempt(item, label)
        if result is None:
            return {"ok": False, "reason": "未能保存 Teams 缓存"}
        done += 1
        if result.get("need_login"):
            need_login = True
            say("Teams 会话需要登录，已收取的帖子将保留")
            break
        if result.get("historyBudgetHit") or (not result.get("ok") and result.get("retryable", True)) or (
            deep and result.get("historyStop") in {"loading-stalled", "read-error"}
        ):
            team, channel, _ = item
            budget_stop = result.get("historyStop") if result.get("historyBudgetHit") else ""
            failed.append(((team, channel, dict(channel)), budget_stop))

    if done == total and not need_login:
        for index, (item, budget_stop) in enumerate(failed, 1):
            if cancelled() or not _remaining(deadline):
                break
            if budget_stop:
                prior = item[2]
                seconds, rounds = _history_limits(prior, scroll_rounds)
                if budget_stop == "deadline" and min(seconds, _remaining(deadline)) <= prior["historyBudgetSec"]:
                    continue
                if budget_stop == "round-limit" and rounds <= prior["historyBudgetRounds"]:
                    continue
            result = attempt(item, f"正在补读频道 {index}/{len(failed)}")
            if result is None:
                return {"ok": False, "reason": "未能保存 Teams 缓存"}
            if result.get("need_login"):
                need_login = True
                break

    incomplete = cancelled() or done < total or not total or any(
        channel.get("error") or not _has_complete_history(channel)
        for _, channel, _ in attempted
    )
    log.info("Teams 帖子阶段结束，耗时 %.2f 秒，已尝试 %d/%d 个频道",
             time.monotonic() - posts_started, done, total)
    start("save", "正在保存 Teams 归档…", None)
    result = _finish(teams, incomplete, catalog_at, catalog_partial)
    if need_login:
        result.update(need_login=True, reason="Teams 需要登录，请点左栏「打开」，登录后再更新")
    return result


def _store_channel_result(channel: dict, result: dict, previous: dict) -> None:
    posts = merge_posts(result.get("posts") or [], previous.get("posts") or [])
    channel.update(posts=posts, nPosts=len(posts),
                   nReplies=sum(len(p.get("replies") or []) for p in posts))
    if "historyComplete" in result:
        stop = result.get("historyStop") or ""
        complete = bool(result["historyComplete"] or
                        _has_complete_history(previous) and stop == "overlap")
        channel.update(historyComplete=complete, historyLimited=not complete, historyStop=stop)
        channel["historyEvidence"] = HISTORY_EVIDENCE if complete else ""
        channel["historyAt"] = (
            time.strftime("%Y-%m-%d %H:%M:%S") if complete else previous.get("historyAt") or ""
        )
    if not cancelled():
        channel.update(checkedAt=time.strftime("%Y-%m-%d %H:%M:%S"),
                       empty=bool(result.get("empty")))
        channel.pop("error", None)
        channel.pop("stale", None)


def _partial_channel_saver(team, channel, previous, publish_channel):
    """长频道分批写盘，应用退出后仍可查看已收取的部分。"""
    if not publish_channel:
        return None
    next_write = 0.0

    def save_partial(posts):
        nonlocal next_write
        if time.monotonic() < next_write:
            return
        partial = dict(channel)
        _store_channel_result(partial, {"posts": posts, "historyComplete": False,
                                        "historyStop": "in-progress"}, previous)
        if not publish_channel(team, partial):
            raise OSError("未能保存 Teams 缓存")
        next_write = time.monotonic() + 9

    return save_partial


def refresh_channel(team_key: str, channel_key: str, rounds: int, progress, phase=None,
                    deep=False, publish_channel=None) -> dict:
    """首次打开补齐这个频道，已有完整归档则读取与旧缓存重叠的新内容。"""
    archive = load()
    team = next((t for t in archive.get("teams") or [] if _team_key(t) == team_key), {})
    channel = next((c for c in team.get("channels") or []
                    if _channel_key(c) == channel_key), {})
    if not channel.get("id"):
        return {"ok": False, "reason": "还没有该频道的来源 ID，请先收取团队与频道"}
    connect_until = time.monotonic() + CONNECT_BUDGET_SEC
    if phase:
        phase("connect", connect_until)
    page, error = _acquire_crawl_page(progress, connect_until)
    if error:
        return error
    previous = dict(channel)
    full = bool(deep or not _has_complete_history(previous))
    history_limits = _history_limits(previous, rounds) if full else None
    deadline = time.monotonic() + (history_limits[0] if full else CHANNEL_BUDGET_SEC)
    if phase:
        phase("posts", None if full else deadline)
    label = "正在归档完整频道历史" if full else "正在更新频道新帖"
    progress(label)

    def count_progress(count):
        progress(f"{label} · 已读 {count} 条帖子")

    checkpoint = _partial_channel_saver(team, channel, previous, publish_channel) if full else None
    result = _attempt_channel(page, team, channel, previous, rounds, full,
                              deadline if full else deadline - 1.5, not full,
                              progress=count_progress, checkpoint=checkpoint,
                              history_limits=history_limits, scoped_deadline=full)
    if not result.get("ok") and result.get("retryable", True) and not (
        cancelled() or result.get("need_login") or not _remaining(deadline)
    ):
        progress("首次读取失败，正在重试")
        result = _attempt_channel(page, team, channel, previous, rounds, full, deadline,
                                  not full, progress=count_progress, checkpoint=checkpoint,
                                  history_limits=history_limits, scoped_deadline=full)
    if phase:
        phase("save", None)
    archive.pop("recovered", None)
    if not save(archive):
        return {"ok": False, "reason": "未能保存 Teams 缓存"}
    return {"ok": bool(result.get("ok")) or cancelled(), "cancelled": cancelled(),
            "need_login": bool(result.get("need_login")),
            "partial": not _has_complete_history(channel),
            "historyComplete": _has_complete_history(channel),
            "reason": result.get("reason") or "", "nPosts": len(channel.get("posts") or [])}


def _finish(teams: list[dict], partial: bool, catalog_at: str, catalog_partial: bool) -> dict:
    """汇总本轮已读内容。浏览器留在当前页供下一次操作复用。"""
    return {
        "ok": True,
        "partial": partial,
        "cancelled": cancelled(),
        "teams": teams,
        "nTeams": len(teams),
        "nChannels": sum(len(t["channels"]) for t in teams),
        "nPosts": sum(c.get("nPosts", 0) for t in teams for c in t["channels"]),
        "nReplies": sum(c.get("nReplies", 0) for t in teams for c in t["channels"]),
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "catalogAt": catalog_at,
        "catalogPartial": catalog_partial,
    }


# ══════════════════════════════════════════════════════════
#  本地存储
# ══════════════════════════════════════════════════════════

CRAWL_FILE = config.DATA_DIR / "teams_crawl.json"


def save(d: dict, *, refresh: bool = False) -> bool:
    """原子写入归档，并保留已有历史。"""
    if d.get("ok") is False:
        return False
    with _CACHE_LOCK:
        old = load()
        combined = _merge_crawls(d, old, refresh=refresh)
        combined.pop("recovered", None)
        combined.pop("unreadable", None)
        for field in ("need_login", "reason", "cancelled"):
            combined.pop(field, None)
        if old.get("recovered"):
            # 主文件损坏时保留仍可用的 .bak。
            return store.write_json_atomic(CRAWL_FILE, combined, backup=False)
        return store.write_json_atomic(CRAWL_FILE, combined)


def save_channel_checkpoint(team: dict, channel: dict) -> bool:
    """逐频道保存收取成果，保留目录顺序及其他频道的归档。"""
    with _CACHE_LOCK:
        archive = _load_archive()
        target = next((t for t in archive.get("teams") or []
                       if _team_key(t) == _team_key(team)), None)
        if target is None:
            return False
        channels = target.get("channels") or []
        for index, saved in enumerate(channels):
            if _channel_key(saved) == _channel_key(channel):
                checkpoint = {**saved, **channel}
                if "posts" in saved or "posts" in channel:
                    posts = merge_posts(channel.get("posts") or [], saved.get("posts") or [])
                    checkpoint.update(posts=posts, nPosts=len(posts),
                                      nReplies=sum(len(post.get("replies") or []) for post in posts))
                if channel.get("checkedAt") and not channel.get("error"):
                    checkpoint.pop("error", None)
                    checkpoint.pop("stale", None)
                channels[index] = checkpoint
                break
        else:
            return False
        recovered = archive.pop("recovered", False)
        archive.pop("unreadable", None)
        archive.update(ok=True, partial=True, at=time.strftime("%Y-%m-%d %H:%M:%S"))
        return store.write_json_atomic(CRAWL_FILE, archive, backup=not recovered)


_merge_warned = False


def _count_posts(d: dict) -> int:
    """缓存里一共有多少条消息（只看已渲染的 posts，不看 nPosts 元数据）。"""
    n = 0
    for t in (d or {}).get("teams") or []:
        for c in t.get("channels") or []:
            posts = c.get("posts")
            if isinstance(posts, list):
                n += len(posts)
            else:
                n += int(c.get("nPosts") or 0)
    return n


def _team_name(team: dict) -> str:
    name = (team.get("name") or "").strip()
    if name.startswith("（未命名团队") or name in ("（团队名缺失）", "未标注团队"):
        return ""
    return name


def _team_key(team: dict) -> str:
    if team.get("id"):
        return f"id:{team['id']}"
    name = _team_name(team)
    if name:
        return f"name:{name}"
    first_id = min((c["id"] for c in team.get("channels") or [] if c.get("id")), default="")
    return f"channel:{first_id}" if first_id else ""


def _channel_key(channel: dict) -> str:
    if channel.get("id"):
        return f"id:{channel['id']}"
    return f"name:{channel.get('name') or ''}"


def _merge_crawls(new: dict, old: dict, *, refresh: bool = False) -> dict:
    """合并按 ID 区分的团队、频道和历史帖子。"""
    groups = [dict(t, channels=[dict(c) for c in t.get("channels") or []])
              for t in new.get("teams") or []]
    for previous in old.get("teams") or []:
        same_id = [t for t in groups if _team_key(t) == _team_key(previous)]
        known_channels = {c["id"] for c in previous.get("channels") or [] if c.get("id")}
        matches = same_id or [
            t for t in groups if
            (not t.get("id") or not previous.get("id")) and
            ((bool(_team_name(t)) and _team_name(t) == _team_name(previous))
             or any(c.get("id") in known_channels for c in t["channels"]))
        ]
        if len(matches) != 1:
            channels = [dict(c, stale=True) if refresh else dict(c)
                        for c in previous.get("channels") or []]
            groups.append(dict(previous, channels=channels))
            continue
        target = matches[0]
        target["id"] = target.get("id") or previous.get("id") or ""
        target["name"] = _team_name(target) or _team_name(previous)
        if previous.get("catalogCheckedAt"):
            target.setdefault("catalogCheckedAt", previous["catalogCheckedAt"])
        channels = {_channel_key(c): c for c in target["channels"]}
        for c in previous.get("channels") or []:
            key = _channel_key(c)
            if key not in channels:
                channels[key] = dict(c, stale=True) if refresh else dict(c)
                continue
            current = channels[key]
            if not refresh and "posts" not in current and "error" not in current and not current.get("checkedAt"):
                current = channels[key] = {**c, **current}
            posts = merge_posts(current.get("posts") or [], c.get("posts") or [])
            current.update(posts=posts, nPosts=len(posts),
                           nReplies=sum(len(p.get("replies") or []) for p in posts))
            current["name"] = current.get("name") or c.get("name") or ""
            for field in ("historyLimited", "historyComplete", "historyAt", "historyStop", "historyEvidence",
                          "historyBudgetSec", "historyBudgetRounds", "historyBudgetHit"):
                if field in c:
                    current.setdefault(field, c[field])
            if c.get("attemptedAt"):
                current.setdefault("attemptedAt", c["attemptedAt"])
            if not current.get("checkedAt"):
                current["checkedAt"] = c.get("checkedAt") or ""
                if refresh:
                    current["stale"] = True
        target["channels"] = list(channels.values())
    return {**new, "teams": groups}

def load() -> dict:
    """读取全量抓取结果。

    ★ 解析失败时**先试 .bak**，并把「损坏」这件事记进 warning。
      以前无论哪种失败都静默返回空 dict —— 调用方分不清
      「真的没有数据」和「文件坏了」，后者会被随后的 save() 固化成空。
    """
    with _CACHE_LOCK:
        return _load_archive()


def _load_archive() -> dict:
    bak = CRAWL_FILE.with_name(CRAWL_FILE.name + ".bak")
    main_d = None
    bak_d = None

    for f in (CRAWL_FILE, bak):
        if not f.exists():
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                if f is CRAWL_FILE:
                    main_d = d
                else:
                    bak_d = d
            else:
                log.warning("%s 内容不是对象，忽略", f.name)
        except Exception as e:
            log.warning("读 %s 失败：%s", f.name, e)

    if main_d is None:
        if bak_d is not None:
            log.warning("teams_crawl.json 损坏，已从 .bak 恢复读取")
            return {**bak_d, "recovered": True}
        return {"teams": [], "at": "", "unreadable": CRAWL_FILE.exists() or bak.exists()}
    if not (main_d.get("at") or main_d.get("teams")) and bak_d and (
        bak_d.get("at") or bak_d.get("teams")
    ):
        log.warning("主归档没有有效快照，正在查看 Teams 备份")
        return {**bak_d, "recovered": True}

    #  ★ 主文件"少得多"时用 .bak 补回来 ★
    #    写入是原子的，所以文件不会坏；但部分抓取会把主文件写瘦，
    #    表现为「Teams 页突然只剩一个团队」。这里按消息条数判断，
    #    少了至少 5 条且不到旧数据的一半，就把旧历史并回来。
    if bak_d is not None:
        n_main = _count_posts(main_d)
        n_bak = _count_posts(bak_d)
        if (main_d.get("partial") and n_main < n_bak) or (
            n_bak - n_main >= 5 and n_main * 2 < n_bak
        ):
            try:
                merged = _merge_crawls(main_d, bak_d)
                #  只提示一次：load() 每次渲染都会调，逐次刷屏没有意义
                global _merge_warned
                if not _merge_warned:
                    _merge_warned = True
                    log.warning(
                        "Teams 缓存比 .bak 少很多（%d → %d 条），"
                        "已合并历史回来（现 %d 条）",
                        n_main, n_bak, _count_posts(merged))
                return merged
            except Exception as e:
                log.warning("合并 Teams 历史失败，按原样使用：%s", e)
    return main_d


# ══════════════════════════════════════════════════════════
#  读缓存时的清洗
#
#  ★ 为什么要在「读」的时候也洗一遍：
#
#    修好抓取逻辑只对**以后新抓的**数据有用。
#    已经存在 data/teams_crawl.json 里的旧数据，
#    正文里那句「3 个赞表情符号。 3」是**当时就烤进去的** ——
#    用户在重新抓取之前，还是会看到那行莫名其妙的字。
#
#    所以读的时候顺手过一遍。成本很低（一条正则），
#    而且这样「修完立刻见效」，不需要用户手动重新抓。
#
#  ★ 只删，不改别的字 —— 正则写得尽量窄：
#      「N 个X表情符号。」  X 最多 16 个字符
#    宁可漏掉个别怪写法，也不要误伤正常句子
#    （比如学生真的在消息里写「表情符号」这个词的时候）。
# ══════════════════════════════════════════════════════════

#  ① 「N 个X表情符号。」（可选吃掉后面的裸数字）
#
#  ★ 这个正则踩过一下，值得说明白 ——
#    原文里连着两句的情况很常见：
#        '... 1 个爱心表情符号。 1 个沮丧表情符号。'
#    第一版写成 `...表情符号\s*[。.]?\s*\d*`，那个 `\d*` 是**贪心**的：
#    它把第二句开头的「1」也吞了，于是第二句只剩下
#    「个沮丧表情符号。」—— 洗不干净，反而更乱。
#
#    所以拆成两个分支，用负向先行断言卡住：
#      分支 A：后面的裸数字**如果又跟着「个」**，说明它是下一条的
#              数量，不能吃 → 这个分支不成立
#      分支 B：只吃「N 个X表情符号。」本身，不碰后面的数字
_RE_JUNK1 = re.compile(
    r"(?:\d+\s*个\s*[^\s。，,]{0,16}?表情符号\s*[。.]\s*\d+(?!\s*个)"
    r"|\d+\s*个\s*[^\s。，,]{0,16}?表情符号\s*[。.]?)")

#  ② 只剩「N 个表情符号」的简写（X 为空）
_RE_JUNK2 = re.compile(r"\d+\s*个\s*表情符号\s*[。.]?\s*\d*(?!\s*个)")

#  ③ 连数量都掉了的残句：「个沮丧表情符号。」——
#     是上面两条吃剩的，最后再兜一遍
_RE_JUNK3 = re.compile(r"个\s*[^\s。，,]{0,16}?表情符号\s*[。.]?\s*\d*")

#  ③ 从噪音里把反应**还原**出来：「3 个赞表情符号。」→ (『赞』, 3)
#     老缓存里没有 reactions 字段（那是后面才加的），
#     但这句噪音里其实带着完整信息 —— 表情名和数量都在。
#     与其删掉，不如先捞出来当反应数据用。
_RE_REAC = re.compile(r"(\d+)\s*个\s*([^\s。，,]{0,16}?)表情符号")


def _salvage_reactions(text: str) -> list[dict]:
    """从「N 个X表情符号。」里把反应捞出来。

    老缓存没有 reactions 字段，但正文里这句噪音带着
    「表情名 + 数量」两个信息。捞出来就能直接当反应显示，
    不用等用户重新抓一遍。

    认不出表情名的（表里没有）就丢掉 —— 编一个错的更糟。
    """
    if not text or "表情符号" not in text:
        return []
    out: list[dict] = []
    for m in _RE_REAC.finditer(text):
        try:
            n = int(m.group(1))
        except ValueError:
            continue
        name = (m.group(2) or "").strip()
        ch = EMO_CN.get(name)          # 只认得的才收
        if not ch:
            continue
        hit = next((x for x in out if x["emoji"] == ch), None)
        if hit:
            hit["n"] += n
        else:
            out.append({"emoji": ch, "n": n})
    return out


def _clean_junk(s: str) -> str:
    """洗掉反应区漏进正文的读屏文本。"""
    if not s or "表情符号" not in s:
        return s            # 绝大多数消息没有这个词，直接放行
    out = _RE_JUNK1.sub(" ", s)
    out = _RE_JUNK2.sub(" ", out)
    #  ③ 兜底：上面两条吃剩的残句（数量和「个」之间的东西被吃掉了）
    out = _RE_JUNK3.sub(" ", out)
    #  压掉因此产生的多余空格（换行保留，段落结构不能动）
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"[ \t]+([，,。.！!？?])", r"\1", out)
    return out.strip()


def _clean_tree(node) -> None:
    """递归清洗一棵消息树（就地改），顺手把反应捞出来。

    ★ 踩过一下：这个列表里**漏了 "teams"** ——
      于是整棵树一条都没洗到，但表面上「大部分消息是干净的」
      （因为它们本来就没噪音），很容易误判成「已经修好了」。
      实际跑一遍真缓存才发现 10 条全在。
      → 测这类清洗**必须用真实数据**，不能只看「看起来没问题」。
    """
    if isinstance(node, list):
        for x in node:
            _clean_tree(x)
        return
    if not isinstance(node, dict):
        return

    for key in ("text", "title"):
        v = node.get(key)
        if isinstance(v, str) and "表情符号" in v:
            #  先把反应捞出来（老缓存靠这一步补上 reactions 字段）
            if not node.get("reactions"):
                got = _salvage_reactions(v)
                if got:
                    node["reactions"] = got
            node[key] = _clean_junk(v)

    for key in ("replies", "posts", "channels", "teams"):
        if key in node:
            _clean_tree(node[key])


def _msg_blob(m: dict) -> str:
    """把一条消息里**所有能看见的文字**拼成一个搜索串（小写）。

    ★ 只搜 title/text/author 是不够的（实测踩过）：
      正文经常只是"见附件"，真正的内容在附件名或 PDF 里；
      讨论的关键信息又常常写在回复里。
      这些只要在本地缓存里，就应该能搜到。
    """
    parts: list[str] = [
        m.get("title") or "",
        m.get("text") or "",
        m.get("author") or "",
        m.get("file_text") or "",
        m.get("file_note") or "",
    ]
    for a in (m.get("attachments") or []):
        if isinstance(a, dict):
            parts.append(a.get("name") or "")
        elif isinstance(a, str):
            parts.append(a)
    for r in (m.get("replies") or []):
        if isinstance(r, dict):
            parts.append(r.get("author") or "")
            parts.append(r.get("text") or "")
    return " ".join(parts).lower()


def _split_terms(keyword: str) -> list[str]:
    """把搜索词拆成多个词：空格 / 逗号 / 顿号 / 分号都算分隔。

    ★ 为什么不是整串子串匹配：
      Teams 自己的搜索是「多词同时命中」——
      搜 "林里 鸭子" 期望的是两个词都在同一条消息里，
      而不是消息里真的连着写下 "林里 鸭子" 这四个字符。
    """
    import re as _re
    k = (keyword or "").strip().lower()
    if not k:
        return []
    return [x for x in _re.split(r"[\s,，、;；]+", k) if x]


def _post_time(post: dict) -> datetime | None:
    epoch = post.get("timestampMs")
    if isinstance(epoch, int) and 10**12 <= epoch < 10**13:
        try:
            return datetime.fromtimestamp(epoch / 1000)
        except (OSError, OverflowError, ValueError):
            pass
    return None


def all_messages(keyword: str = "", date: str = "",
                 channel: str = "", team: str = "", *, data: dict | None = None) -> list[dict]:
    """从本地缓存里筛消息（不联网）。

    每条消息都会补上界面需要的派生字段：
        team / channel     来源（用于分组）
        date               归一后的日期，形如 ``2026-09-02``
        timeLabel          显示用，形如 ``9/2 9:40``
        kind               ``ec`` / ``homework`` / ``post``（用于打标签）
        replyCount/replies 回复

    keyword  按标题 / 正文 / 作者模糊匹配（大小写不敏感）
    date     形如 ``2025-09-02`` / ``9/2`` / ``9月2日``
    channel  频道名包含该串
    team     团队名包含该串
    """
    d = load() if data is None else data
    #  读的时候顺手洗一遍 —— 老缓存里可能烤着反应区的噪音
    #  （见 _clean_junk 的说明：修抓取逻辑只管以后，读的时候洗才立刻见效）
    _clean_tree(d)
    #  用抓取时间来补年份（Teams 的时间戳不带年）
    year = _year_from(d.get("at") or "")

    kw = (keyword or "").strip().lower()
    terms = _split_terms(keyword)
    ch_f = (channel or "").strip().lower()
    tm_f = (team or "").strip().lower()
    dt = (date or "").strip()

    out: list[dict] = []
    for t in d.get("teams") or []:
        tname = _team_name(t)
        if tm_f and tm_f not in tname.lower():
            continue
        for c in t.get("channels") or []:
            cname = c.get("name") or ""
            if ch_f and ch_f not in cname.lower():
                continue
            for m in c.get("posts") or []:
                if terms:
                    blob = _msg_blob(m)
                    #  多词：每一个词都要出现在这条消息里（AND）
                    if not all(t in blob for t in terms):
                        continue
                posted = _post_time(m)
                iso = posted.date().isoformat() if posted else _time_to_iso(m.get("time") or "", year)
                time_label = posted.strftime("%Y-%m-%d %H:%M") if posted else (m.get("time") or "").strip()
                if dt:
                    match_time = f"{posted.month}/{posted.day} {posted:%H:%M}" if posted else time_label
                    matched = iso == dt if re.fullmatch(r"\d{4}-\d{2}-\d{2}", dt) else _date_hit(match_time, dt)
                    if not matched:
                        continue

                row = dict(m)
                row["team"] = tname
                row["channel"] = cname
                row["teamId"] = t.get("id") or ""
                row["channelId"] = c.get("id") or ""
                row["teamKey"] = _team_key(t)
                row["channelKey"] = _channel_key(c)
                #  派生字段
                row["date"] = iso or "未标注日期"
                row["timeLabel"] = time_label
                row["kind"] = _kind_of(row)      # ★ 传 row（它才有 channel）
                out.append(row)

    out.sort(key=lambda m: (m["date"] if m["date"] != "未标注日期" else "",
                            _time_sort_key(m["timeLabel"])[-1],
                            m["timestampMs"] if isinstance(m.get("timestampMs"), int) else 0), reverse=True)
    return out


def _year_from(at: str) -> int:
    """从 ``2026-09-22 13:38:05`` 里取年份。"""
    m = re.match(r"^(\d{4})", (at or "").strip())
    return int(m.group(1)) if m else time.localtime().tm_year


def _time_to_iso(ts: str, year: int) -> str:
    """把 Teams 的时间戳归一成 ``YYYY-MM-DD``。

    能认的写法：
        ``9/2 9:40``        → 本年
        ``9/2/26 9:40``     → 指定年
        ``2026/9/2 9:40``   → 完整
        ``昨天 13:34``      → 相对今天
        ``星期五 19:44``    → 最近的那个周五
    认不出来返回空串（调用方会给「未标注日期」）。
    """
    ts = (ts or "").strip()
    if not ts:
        return ""

    m = re.match(r"^(\d{4})/(\d{1,2})/(\d{1,2})", ts)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"

    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})", ts)
    if m:
        y = int(m.group(3))
        if y < 100:
            y += 2000
        return f"{y:04d}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"

    m = re.match(r"^(\d{1,2})/(\d{1,2})\s", ts)
    if m:
        return f"{year:04d}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"

    #  相对日期
    today = date.today()
    if ts.startswith("昨天"):
        d = today - timedelta(days=1)
        return d.isoformat()
    if ts.startswith("今天"):
        return today.isoformat()

    m = re.match(r"^星期([一二三四五六日天])", ts)
    if m:
        want = "一二三四五六日天".index(m.group(1))
        #  星期一 = 0 ... 星期日 = 6
        cur = today.weekday()
        delta = (want - cur) % 7
        if delta == 0:
            delta = 7          # 说「星期X」一般是过去的那天
        return (today - timedelta(days=delta)).isoformat()

    return ""


def _kind_of(m: dict) -> str:
    """判断消息类型（给界面打标签用）。

    ec        —— 在 English Corner 频道里
    homework  —— 标题或正文里有作业 / homework / due 之类
    post      —— 其余

    注意：传进来的应该是带 `channel` 字段的整条记录，
    不是原始帖对象（原始帖没有 channel）。
    """
    blob = " ".join((
        m.get("title") or "", m.get("text") or "",
    )).lower()
    ch = (m.get("channel") or "").lower().strip()

    #  English Corner 频道：名字里带 english corner，或就叫 ec
    if "english corner" in ch or "ec " in ch or ch == "ec" \
            or ch.startswith("ec-") or ch.startswith("ec_"):
        return "ec"
    if "english corner" in blob:
        return "ec"
    if re.search(r"homework|作业|assignment|due\b|deadline", blob):
        return "homework"
    return "post"


def _date_hit(ts: str, want: str) -> bool:
    """时间戳匹配。``want`` 支持 2025-09-02 / 9/2 / 9月2日。"""
    ts = (ts or "").strip()
    if not ts:
        return False
    w = want.strip()
    #  统一成 M/D
    m = None
    if "/" in w:
        parts = w.split("/")
        if len(parts) >= 2:
            try:
                m = (int(parts[-2]), int(parts[-1]))
            except ValueError:
                m = None
    if m is None and "月" in w:
        try:
            a, b = w.replace("日", "").split("月")
            m = (int(a), int(b))
        except ValueError:
            m = None
    if m is None and "-" in w:
        parts = w.split("-")
        if len(parts) == 3:
            try:
                m = (int(parts[1]), int(parts[2]))
            except ValueError:
                m = None
    if m is None:
        return w in ts
    return f"{m[0]}/{m[1]}" in ts or f"{m[0]}/{m[1]} " in ts


def _time_sort_key(ts: str) -> tuple:
    """把各种时间写法归一成可排序的键（越新越大）。

    解析不出来的排最后（不是最前），免得脏数据污染列表头部。
    """
    import re as _re
    ts = (ts or "").strip()
    if not ts:
        return (0, 0, 0, 0)
    m = _re.match(r"^(\d{1,2})/(\d{1,2})\s+(\d{1,2}):(\d{2})", ts)
    if m:
        return (2, int(m.group(1)), int(m.group(2)),
                int(m.group(3)) * 60 + int(m.group(4)))
    m = _re.search(r"(\d{1,2}):(\d{2})", ts)
    if m:
        #  相对日期（昨天 / 星期X）没有年月，给个较低的档位
        return (1, 0, 0, int(m.group(1)) * 60 + int(m.group(2)))
    return (0, 0, 0, 0)


def stats(data: dict | None = None) -> dict:
    """本地缓存的概览（给界面显示用）。"""
    d = load() if data is None else data
    teams = d.get("teams") or []
    n_posts = _count_posts(d)
    n_replies = sum(len(p.get("replies") or []) for t in teams
                    for c in t.get("channels") or [] for p in c.get("posts") or [])
    return {
        "at": d.get("at") or "",
        "ready": bool(teams),
        "catalogAt": d.get("catalogAt") or "",
        "catalogPartial": bool(d.get("catalogPartial")),
        "partial": bool(d.get("partial")),
        "recovered": bool(d.get("recovered")),
        "unreadable": bool(d.get("unreadable")),
        "nTeams": len(teams),
        "nChannels": sum(len(t.get("channels") or []) for t in teams),
        "nPosts": n_posts,
        "nReplies": n_replies,
        "teams": [{
            "name": _team_name(t),
            "id": t.get("id") or "",
            "key": _team_key(t),
            "error": t.get("error") or "",
            "catalog": t.get("catalog") or "",
            "channels": [{
                "name": c.get("name") or "",
                "id": c.get("id") or "",
                "key": _channel_key(c),
                "nPosts": len(c.get("posts") or []),
                "nReplies": c.get("nReplies", 0),
                "error": c.get("error") or "",
                "checkedAt": c.get("checkedAt") or "",
                "stale": bool(c.get("stale")),
                "empty": bool(c.get("empty")),
                "historyLimited": bool(c.get("historyLimited")),
                "historyComplete": _has_complete_history(c),
                "historyAt": c.get("historyAt") or "",
                "historyStop": c.get("historyStop") or "",
            } for c in (t.get("channels") or [])],
        } for t in teams],
    }
