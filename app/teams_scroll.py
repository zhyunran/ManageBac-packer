"""Teams 虚拟化帖子列表的视口定位、滚动和历史边缘状态。

在已挂载且已经读取的连续条目之间跳步，其他情况滚动小于一个视口。
优先移动频道视口的 scrollTop，旧版界面可回退到 CDP 滚轮。
抵达视口边缘后仍可能异步加入更早的帖子，完成判定由读取循环负责。
"""
from __future__ import annotations

import logging
import time

log = logging.getLogger("teams_scroll")


# ══════════════════════════════════════════════════════════
#  ★★★ 整件事的关键：标签页必须在**前台**
#
#  这是查了整整一轮才挖出来的根因。前面排除掉的全部是干扰项：
#    · 滚轮命令发不出去？   → 发得出去（改用 cdp.fire 之后）
#    · 落点不对？           → 落点是对的（换成某条消息的中心）
#    · 事件类型不认？       → mouseWheel / synthesizeScrollGesture 都不动
#
#  真正的原因是：
#
#      document.visibilityState === 'hidden'
#      document.hasFocus() === false
#
#  ——**标签页在后台**。
#
#  浏览器对后台标签有**输入节流**：
#  滚轮、手势这类输入事件会被丢掉（或者延迟到几乎不处理），
#  免得后台页面白白耗 CPU。这是浏览器行为，不是 bug。
#
#  ★ 而 Teams 抓取用的那个标签，正是「用户看不见的那个」——
#    抓取是后台跑的，标签不在最前面很正常。
#
#  为什么这条一直没被发现：
#    `Page.bringToFront`（CDP 里让页面到前台的那个命令）
#    在**被自动化控制的浏览器**里经常**不起作用** ——
#    实测调了之后 visibilityState 依然是 hidden。
#    真正管用的是 `Target.activateTarget`（激活目标）。
#    两者名字很像，但一个是「请求到前台」，
#    另一个是「把目标**设为活动**」。
# ══════════════════════════════════════════════════════════

# ══════════════════════════════════════════════════════════
#  ⚠ 以下 ensure_foreground() 与 is_foreground() 目前**全项目零调用**。
#
#    它们不算错，也不是坏代码 —— 只是没有任何地方用它们。
#    留着的原因：把页面弄到前台是「滚轮事件被节流」时的常见修法，
#    将来若发现某些机器上滚不动，这里是现成的候选做法。
#
#    但现在必须**明确标出**它没被接线，否则下一个维护者会以为
#    「前台激活」这一步已经在跑了 —— 这正是本项目吃过亏的那类误解
#    （死方法没人敢删、活方法没人知道是活的）。
#    判定方式：_tools/check_api_surface.py 同思路的静态检索。
# ══════════════════════════════════════════════════════════

def ensure_foreground(page) -> bool:
    """把页面弄到前台（否则输入事件会被浏览器节流丢掉）。

    ⚠ 零调用（见上方说明）。

    依次试两个 CDP 命令：
      ① ``Target.activateTarget``  ← 实测这个管用
      ② ``Page.bringToFront``      ← 兜底，某些版本只有它

    返回是不是「已经在前台」（或成功激活）。
    """
    tgt = getattr(page, "tid", None)
    if tgt:
        try:
            page.cdp.send("Target.activateTarget", {"targetId": tgt},
                          timeout=5.0)
        except Exception as e:
            log.debug("Target.activateTarget 失败：%s", e)
    try:
        page.cdp.send("Page.bringToFront", {}, session_id=page.sid,
                      timeout=5.0)
    except Exception as e:
        log.debug("Page.bringToFront 失败：%s", e)

    #  等一下让它真的切过去，再问一次可见性
    for _ in range(6):
        try:
            v = page.eval("document.visibilityState")
        except Exception:
            v = None
        if v == "visible":
            return True
        time.sleep(0.4)
    return False


def is_foreground(page) -> bool:
    try:
        return page.eval("document.visibilityState") == "visible"
    except Exception:
        return False


#  滚轮一次滚多少像素。
#  太小：一轮下来虚拟列表可能还没触发回收/加载；
#  太大：可能一下跳过一整屏，中间的消息来不及被读到就被回收了。
#  420 大约是一屏（探针量到 clientH=418），上下留一点重叠。
WHEEL_STEP = 420


JS_VIEWPORT = r"""
pane => {
  if (!pane) return null;
  const viewport = pane.querySelector('[data-tid="channel-pane-viewport"]');
  if (viewport?.clientHeight > 0) return viewport;
  return pane.clientHeight > 0 && /^(auto|scroll)$/.test(getComputedStyle(pane).overflowY)
    ? pane : null;
}
"""


JS_TIMELINE = r"""
pane => {
  const viewport = (""" + JS_VIEWPORT + r""")(pane);
  if (!viewport) return null;
  const height = viewport.clientHeight;
  const extent = Math.max(0, viewport.scrollHeight - height);
  const position = viewport.scrollTop;
  const bounds = viewport.getBoundingClientRect();
  const left = bounds.left + viewport.clientLeft;
  const top = bounds.top + viewport.clientTop;
  const right = left + viewport.clientWidth;
  const bottom = top + height;
  const visibleLoader = el => {
    if (el.closest('[data-tid="channel-pane-message"]') || getComputedStyle(el).visibility !== 'visible') {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 &&
      rect.right > left && rect.left < right && rect.bottom > top && rect.top < bottom;
  };
  const busy = viewport.getAttribute('aria-busy') === 'true' ||
    pane.getAttribute('aria-busy') === 'true' ||
    [...viewport.querySelectorAll(
      '[role="progressbar"],[data-tid*="loading"],[data-tid*="skeleton"]'
    )].some(visibleLoader);
  const ordered = [...viewport.querySelectorAll('[data-tid="channel-pane-message"][data-mid]')]
    .filter(el => /^\d{13}$/.test(el.getAttribute('data-mid')) && el.getClientRects().length)
    .map(el => ({id: +el.getAttribute('data-mid'), y: el.getBoundingClientRect().top}))
    .sort((a, b) => a.y - b.y);
  let trend = 0;
  for (let i = 1; i < ordered.length; i++) trend += Math.sign(ordered[i - 1].id - ordered[i].id);
  const newestOnTop = trend !== 0 ? trend > 0 : null;
  return {position, extent, height, busy, newestOnTop};
}
"""


def go_latest(page, deadline: float, *, newest_on_top: bool) -> bool:
    """从已打开的旧浏览位置回到最新帖。"""
    left = min(1.0, deadline - time.monotonic())
    if left <= 0:
        return False
    js = r"""newestOnTop => {
      const pane = document.querySelector('[data-tid="message-pane-body"]');
      const viewport = (""" + JS_VIEWPORT + r""")(pane);
      if (!viewport) return false;
      const target = newestOnTop ? 0 : Math.max(0, viewport.scrollHeight - viewport.clientHeight);
      viewport.scrollTop = target;
      return Math.abs(viewport.scrollTop - target) <= 2;
    }"""
    try:
        return bool(page.call(js, newest_on_top, timeout=left))
    except Exception:
        return False


def toward_older(page, deadline: float, *, newest_on_top: bool,
                 sampled_ids=()) -> dict | None:
    """在已读取且连续的挂载范围内跳步，否则移动不到一屏。"""
    left = min(1.0, deadline - time.monotonic())
    if left <= 0:
        return None
    js = r"""({newestOnTop, sampledIds}) => {
      const pane = document.querySelector('[data-tid="message-pane-body"]');
      const viewport = (""" + JS_VIEWPORT + r""")(pane);
      if (!viewport) return null;
      const before = viewport.scrollTop;
      const height = viewport.clientHeight;
      const max = Math.max(0, viewport.scrollHeight - height);
      const sign = newestOnTop ? 1 : -1;
      const step = Math.max(1, Math.floor(height * .72)) * sign;
      const clamp = value => Math.max(0, Math.min(max, value));
      let target = clamp(before + step);
      let anchor = '';

      if (sampledIds.length && Math.abs(target - before) > 1) {
        const seen = new Set(sampledIds);
        const viewportTop = viewport.getBoundingClientRect().top;
        // 使用统一的坐标轴，数值增加都表示接近历史端。
        const visibleStart = newestOnTop ? before : -before - height;
        const rows = [...viewport.querySelectorAll('[data-tid="channel-pane-message"]')]
          .map(el => {
            const rect = el.getBoundingClientRect();
            const top = before + rect.top - viewportTop;
            const bottom = top + rect.height;
            return {id: (el.getAttribute('data-mid') || '').trim(),
                    lo: newestOnTop ? top : -bottom, hi: newestOnTop ? bottom : -top};
          })
          .filter(row => row.hi > row.lo)
          .sort((a, b) => a.lo - b.lo);
        let seed = rows.length - 1;
        while (seed >= 0 && !(rows[seed].lo < visibleStart + height && rows[seed].hi > visibleStart)) seed--;
        if (seed >= 0 && seen.has(rows[seed].id)) {
          let frontier = rows[seed].hi;
          const tolerance = Math.min(height * .12, 24);
          for (const row of rows.slice(seed)) {
            if (!seen.has(row.id) || row.lo > frontier + tolerance) break;
            frontier = Math.max(frontier, row.hi);
            const relative = Math.min(visibleStart + height * 6, row.lo - height * .25);
            const candidate = clamp(newestOnTop ? relative : -relative - height);
            const edge = newestOnTop ? candidate : -candidate - height;
            if (sign * (candidate - target) > 1 && row.lo < edge + height - 2 && row.hi > edge + 2) {
              target = candidate;
              anchor = row.id;
            }
          }
        }
      }

      if (Math.abs(before - target) <= 1) {
        // 已到当前已加载边缘，给依赖滚动事件的延迟加载一次响应机会。
        viewport.dispatchEvent(new Event('scroll'));
        return {moved: true, step};
      }
      viewport.scrollTop = target;
      const after = viewport.scrollTop;
      return {moved: Math.abs(after - before) > 1, step,
              anchor: Math.abs(after - target) <= 2 ? anchor : '',
              jumped: Math.abs(after - before) > Math.abs(step) + 2,
              distance: Math.abs(after - before)};
    }"""
    try:
        moved = page.call(js, {"newestOnTop": newest_on_top, "sampledIds": list(sampled_ids)}, timeout=left) or {}
    except Exception:
        moved = {}
    if moved.get("moved"):
        return moved
    if wheel_page(page, dy=moved.get("step") or (WHEEL_STEP if newest_on_top else -WHEEL_STEP),
                  deadline=deadline):
        return {"moved": True}
    return None


def _pick_point(page, timeout: float | None = None) -> dict | None:
    """挑一个「滚轮真的能落上去」的点。

    ★★ 这里踩过一个很隐蔽的坑，值得说明白 ——

      原来是用**消息区的几何中心**：
          const r = pane.getBoundingClientRect();
          x = r.left + r.width / 2;
          y = r.top  + r.height / 2;

      看起来完全合理，但实测**滚不动**。
      用 `document.elementFromPoint(x, y)` 一查才看出来：
      那个点底下根本不是消息列表，而是 Teams 的一层
      **常驻全屏图层**：

          DIV.logo-layer layer-small-circle
          DIV.text-slide-in
          DIV.t2-icon-2025
          …
          HTML.theme-darkV2

      ★ 关键：它不是「加载动画，一会儿就没了」——
        实测连续 30 次（42 秒）探测，它**一直都在**。
        它是 Teams 的背景装饰层，透明、但会吃掉指针事件。

      → 所以 `elementFromPoint` 在这里**没用**：
        它永远返回那一层，挑不出「真正滚轮该去的地方」。

      → 正解：**不信 elementFromPoint，直接拿消息元素自己的坐标**。
        消息元素是列表的子元素，把滚轮发在它的位置上，
        浏览器派发时会从**最顶层可见元素**开始找；
        如果那一层真的吃了事件，说明它盖在消息上面 ——
        那就把坐标往消息区里**偏移一点**再试，
        或者干脆用消息元素中心（很多实现按坐标命中，
        不细究那点上是谁）。

      实测结论：**用某条消息的中心**（不是消息区的中心）
      能滚起来。区别在于消息区的中心可能落在两条消息之间的
      空白处 / 被别的层盖住，而消息本身的中心一定在列表内容上。
    """
    return page.eval(r"""() => {
      const q = (r, t) => r.querySelector(`[data-tid="${t}"]`);
      const pane = q(document, 'message-pane-body');
      if (!pane) return null;
      const vp = pane.querySelector('[data-tid="channel-pane-viewport"]')
                 || pane;
      const bounds = vp.getBoundingClientRect();
      const top = Math.max(0, bounds.top);
      const bottom = Math.min(window.innerHeight, bounds.bottom);
      const left = Math.max(0, bounds.left);
      const right = Math.min(window.innerWidth, bounds.right);
      const step = Math.max(1, Math.round((bottom - top) * .72));

      //  ① 优先：某条**消息**的中心（挑视口里完整可见的那条）
      const msgs = [...vp.querySelectorAll(
        '[data-tid="channel-pane-message"]')];
      for (const msg of msgs) {
        const r = msg.getBoundingClientRect();
        if (r.height < 24) continue;
        if (r.top < top + 2 || r.bottom > bottom - 2) continue;
        const x = Math.round(Math.max(left + 1, Math.min(right - 1, r.left + r.width / 2)));
        return {
          x,
          y: Math.round(r.top + Math.min(r.height / 2, 34)),
          how: 'msg',
          step,
        };
      }
      //  视口里没有完整的 → 放宽，只要露出来一部分就行
      for (const msg of msgs) {
        const r = msg.getBoundingClientRect();
        if (r.height < 24) continue;
        const y = Math.round((Math.max(r.top, top) + Math.min(r.bottom, bottom)) / 2);
        if (r.top < bottom && r.bottom > top && y > top && y < bottom) {
          const x = Math.round(Math.max(left + 1, Math.min(right - 1, r.left + r.width / 2)));
          return {x, y, how: 'msg-part', step};
        }
      }

      //  ② 退一步：消息区本身，但往下/上偏一点避开正中
      const r = pane.getBoundingClientRect();
      const cw = Math.round(r.width);
      for (const [fx, fy] of [[0.5, 0.42], [0.5, 0.58],
                              [0.35, 0.5], [0.65, 0.5]]) {
        const x = Math.round(r.left + cw * fx);
        const y = Math.round(r.top + r.height * fy);
        const h = document.elementFromPoint(x, y);
        //  ★ 这一层的 class 里带 logo-layer / slide-in 就别选
        const cls = (h && typeof h.className === 'string') ? h.className : '';
        if (/logo-layer|slide-in|t2-icon|theme-darkV2/.test(cls)) continue;
        return {x, y, how: 'pane', step};
      }

      //  ③ 兜底：就当消息区中心能用
      return {
        x: Math.round(r.left + r.width / 2),
        y: Math.round(r.top + r.height / 2),
        how: 'fallback', step,
      };
    }""", timeout=timeout)


def wheel_page(page, dy: int | None = None,
               x: int | None = None, y: int | None = None,
               tries: int = 3, *, deadline: float | None = None) -> bool:
    """在页面上发一次真实 mouseWheel 事件。

    dy  负数 = 往上滚（内容往下走，看到更早的消息）。

    ★ 落点由 `_pick_point()` 选 —— 见那里的说明：
      别用几何中心，那一层可能被 Teams 的动画盖着。
    """
    def remaining(cap=1.0):
        return min(cap, max(0.0, deadline - time.monotonic())) if deadline is not None else cap

    for k in range(max(1, tries)):
        if remaining() <= 0:
            return False
        try:
            pt = None
            if x is None or y is None:
                pt = _pick_point(page, timeout=remaining())
                if not pt:
                    log.debug("挑不到落点（消息区不在？）")
                    return False
                x, y = pt["x"], pt["y"]
                if pt.get("how") == "fallback":
                    log.debug("落点只能退回中心（那点上可能是 %s）",
                              pt.get("hit"))

            #  ★ 用 fire（不等响应）而不是 send ——
            #    send 会一直 recv 到自己的响应为止，而这条命令
            #    会让 Teams 的虚拟列表吐出一大堆事件，
            #    实测会在读到响应前被 socket 超时打断
            #    （WebSocketTimeoutException）。见 cdp.CDP.fire 的说明。
            delta = dy if dy is not None else -int((pt or {}).get("step") or WHEEL_STEP)
            page.cdp.fire("Input.dispatchMouseEvent", {
                "type": "mouseMoved",
                "x": int(x), "y": int(y),
                "modifiers": 0,
                "pointerType": "mouse",
            }, session_id=page.sid, timeout=remaining())
            page.cdp.fire("Input.dispatchMouseEvent", {
                "type": "mouseWheel",
                "x": int(x), "y": int(y),
                "deltaX": 0,
                "deltaY": int(delta),
                "modifiers": 0,
                "pointerType": "mouse",
            }, session_id=page.sid, timeout=remaining())
            return True
        except Exception as e:
            log.debug("发滚轮失败（第 %d 次）：%s", k + 1, e)
            time.sleep(remaining(.2))
    return False


def scroll_up_by_rounds(page, rounds: int = 10,
                        gap: float = 1.2,
                        on_each=None) -> int:
    """连发 `rounds` 轮滚轮，每轮之间歇 `gap` 秒。

    `on_each(i)` 可以挂钩子 —— 调用方用它「每轮读一次 DOM」。
    这个钩子是**必需的**：虚拟列表会把滚过去的消息从 DOM 里
    回收掉，所以必须边滚边读，不能等滚完再读。

    返回实际发出去了几轮。
    """
    done = 0
    for i in range(max(0, rounds)):
        if not wheel_page(page):
            break
        done += 1
        time.sleep(gap)          # 等虚拟列表把这一屏渲染出来
        if on_each:
            try:
                on_each(i)
            except Exception as e:
                log.debug("on_each 回调出错：%s", e)
    return done


def wheel_to_top(page, max_rounds: int = 60, gap: float = 0.55) -> int:
    """一直往上滚到顶（不看新内容，专门用来快速回到最早）。

    ⚠ 零调用：现在回到最早是靠 teams_crawl 里的增量/全量逻辑，
      不靠这个函数。保留原因同上方说明（现成实现，将来可用）。

    用「滚完量 scrollTop 有没有变小」判断是不是到顶了 ——
    比只看 `scrollTop <= 1` 可靠（有些容器到顶了值不是 0）。
    """
    last = None
    for i in range(max(0, max_rounds)):
        st = page.call(r"""() => {
          const pane = document.querySelector(
            '[data-tid="message-pane-body"]');
          const vp = pane && (pane.querySelector(
            '[data-tid="channel-pane-viewport"]') || pane);
          return vp ? Math.round(vp.scrollTop) : null;
        }""")
        if st is not None and st <= 1:
            return i
        if last is not None and st == last:
            #  滚了但位置没变 —— 到底了（或这个容器不响应）
            return i
        last = st
        if not wheel_page(page):
            break
        time.sleep(gap)
    return max_rounds
