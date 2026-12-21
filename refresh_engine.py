"""Transient scheduling state. No message bodies or event objects are queued."""
import asyncio
import copy
import json
import logging
import re
import time
from collections import Counter, deque
from datetime import datetime
from contextlib import asynccontextmanager


class ModelSlots:
    """Non-preemptive FIFO within each priority; cancellation returns granted permits."""
    def __init__(self, limit):
        self.free = limit
        self.waiting = [deque() for _ in range(4)]

    async def acquire(self, level):
        if self.free:
            self.free -= 1
            return
        ticket = asyncio.get_running_loop().create_future()
        queue = self.waiting[level]
        queue.append(ticket)
        try:
            await ticket
        except asyncio.CancelledError:
            if not ticket.cancelled():
                self.release()
            elif ticket in queue:
                queue.remove(ticket)
            raise

    def release(self):
        for queue in self.waiting:
            while queue:
                ticket = queue.popleft()
                if not ticket.done():
                    ticket.set_result(None)
                    return
        self.free += 1

    async def __aenter__(self):
        await self.acquire(0)

    async def __aexit__(self, *args):
        self.release()

    @asynccontextmanager
    async def priority(self, level):
        await self.acquire(level)
        try:
            yield
        finally:
            self.release()

try:
    from .profile_core import quote_scene, safe_timestamp, sanitize_llm_analysis
except ImportError:
    from profile_core import quote_scene, safe_timestamp, sanitize_llm_analysis


async def providers(plugin, umo):
    ctx = plugin.context
    explicit = str(plugin.config.get('llm_provider_id') or '').strip()
    ids = [explicit] if explicit else []
    if not explicit:
        if umo and hasattr(ctx, 'get_current_chat_provider_id'):
            try:
                ids.append(await asyncio.wait_for(ctx.get_current_chat_provider_id(umo), 5))
            except Exception:
                pass
        if not any(ids) and hasattr(ctx, 'get_using_provider_async'):
            try:
                provider = await asyncio.wait_for(ctx.get_using_provider_async(), 5)
                ids.append(provider.meta().id)
            except Exception:
                pass
        if not any(ids):
            ids.append(plugin._tag_engine._default_provider_id(ctx))
    ids.extend(str(plugin.config.get('refresh_fallback_ids') or '').replace('，', ',').split(','))
    return list(dict.fromkeys(x.strip() for x in ids if isinstance(x, str) and x.strip())) or ['']


def classify(exc, provider):
    code = getattr(exc, 'status_code', None)
    if isinstance(exc, TimeoutError):
        return 'timeout'
    if isinstance(exc, ValueError):
        return 'invalid_output'
    if not provider or 'ProviderNotFound' in type(exc).__name__:
        return 'provider_missing'
    if code in (401, 403):
        return 'auth'
    if code == 429:
        return 'rate_limit'
    return 'unavailable' if isinstance(exc, (OSError, RuntimeError)) or str(code).startswith('5') else 'other'


def summaries(slots, policy):
    result = []
    for scene in ('group', 'private'):
        entry = slots.get(scene) or {}
        if entry.get('status') == 'success' and entry.get('policy') == list(policy):
            result.append(dict(src=scene, scene=scene, text=json.dumps(sanitize_llm_analysis(entry), ensure_ascii=False)))
    return result


def fmt(stamp):
    return datetime.fromtimestamp(stamp).strftime('%m-%d %H:%M') if stamp else '暂无'


class RefreshEngine:
    def __init__(self, plugin):
        self.plugin = plugin
        self.retries = {}
        self.origins = {}
        self.seen = {}
        self.fusions = set()
        self.metrics = deque(maxlen=50000)
        self.running = 0
        self.last_provider = ''

    def forget(self, qq):
        for scene in ('group', 'private', 'fused'):
            key = (qq, scene, self.plugin._user_generation(qq))
            self.discard(key)
            self.seen.pop(key, None)
            self.origins.pop(key, None)

    def discard(self, key):
        self.plugin._activity_pending.pop(key, None)
        self.retries.pop(key, None)
        self.fusions.discard(key)

    def observe(self, key, text, umo):
        p = self.plugin
        if key not in self.seen and len(self.seen) >= 2 * p._max_tracked():
            return
        self.origins[key] = umo
        norm = re.sub(r'[\W_]+', '', text.casefold())
        if len(norm) < 2 or re.fullmatch(r'哈+|嗯+|好+|收到|确实|对+|哈哈哈|笑死|image|表情', norm):
            return
        recent = self.seen.setdefault(key, deque(maxlen=12))
        now = time.monotonic()
        token = hash(norm)
        if any(t == token and now - stamp < 900 for t, stamp in recent):
            return
        recent.append((token, now))
        weight = 2 if len(norm) >= 8 and re.search('我(?:最近|打算|开始|决定|准备|不再|喜欢|改成)', norm) else 1
        limit = p.config['active_refresh_messages']
        p._activity_pending[key] = min(limit, p._activity_pending.get(key, 0) + weight)

    def record(self, status, ms, provider):
        self.metrics.append((time.time(), status, ms))
        self.last_provider = provider

    def diagnostics(self, qq):
        p = self.plugin
        now = int(time.time())
        if not qq:
            records = [row for row in self.metrics if row[0] >= now - 86400]
            counts = Counter(row[1] for row in records)
            calls = len(records) - counts['cache']
            avg = sum(r[2] for r in records) // max(1, calls)
            ready = sum(v >= p.config['active_refresh_messages'] for v in p._activity_pending.values())
            return (f'画像状态 · 本次加载以来近24小时（最多5万条）\n最近模型：{self.last_provider or "暂无"}\n'
                    f'达标待更新 {ready} · 后台执行 {self.running} · 待融合 {len(self.fusions)} · 重试 {len(self.retries)}\n'
                    f'成功 {counts["success"]} · 失败 {calls-counts["success"]} · 缓存 {counts["cache"]} · 平均耗时 {avg}ms\n'
                    f'统计人数 {len(p._stats)} · 有成功记录 {sum(any(v.get("status")=="success" for v in (root.get("slots") or {}).values()) for root in p._tags_cache.values() if isinstance(root, dict))}')
        lines = [f'画像诊断 · {qq}']
        slots = (p._tags_cache.get(qq) or {}).get('slots') or {}
        for name, label in [('group','群聊'), ('private','私聊'), ('fused','融合')]:
            key = (qq, name, p._user_generation(qq))
            entry = slots.get(name) or {}
            stamp = safe_timestamp(entry.get('time'), now)
            last = safe_timestamp(entry.get('refresh_time'), now) or stamp
            retries, due = self.retries.get(key, (0, 0))
            if entry.get('retry_exhausted') and not retries:
                lines.append(label + '：重试已耗尽，等待新材料或查询')
            wait = max(0, int(due - time.monotonic())) if retries else max(0, last+p.config['active_refresh_interval']-now) if name != 'fused' else 0
            lines.append(f'{label}：成功 {fmt(stamp if entry.get("status")=="success" else 0)} · 尝试 {fmt(last)}\n'
                         f'有效分 {p._activity_pending.get(key,0)} · 重试 {retries} · 等待 {wait}s · 长期特点 {len(entry.get("long_term_traits") or [])} · {entry.get("error_category") or entry.get("refresh_status") or entry.get("status","暂无")}')
        return '\n'.join(lines)

    def retry(self, key):
        attempt = self.retries.get(key, (0, 0))[0]
        if attempt >= 3:
            self.retries.pop(key, None)
            qq, scene, _ = key
            entry = ((self.plugin._tags_cache.get(qq) or {}).get('slots') or {}).get(scene)
            if entry:
                entry['retry_exhausted'] = True
                self.plugin._tags_dirty = True
            return
        self.retries[key] = (attempt + 1, time.monotonic() + (60, 300, 900)[attempt])
        if key[1] == 'fused':
            self.fusions.add(key)
        else:
            self.plugin._activity_pending[key] = self.plugin.config['active_refresh_messages']

    async def run(self):
        p = self.plugin
        # High-value conversations first. Keep one model permit for interactive work.
        keys = list(p._activity_pending)
        keys.sort(key=lambda k: (k in self.retries, -p._activity_pending[k]))
        workers = max(1, p.config['llm_max_concurrency'] - 1)
        async def batch(items):
            queue = deque(items)
            async def worker():
                while queue:
                    key = queue.popleft()
                    try:
                        await self.process(key)
                    except Exception as exc:
                        logging.getLogger(__name__).warning('user_profile: background error=%s', type(exc).__name__)
                        if key[2] == p._user_generation(key[0]):
                            self.retry(key)
            await asyncio.gather(*(worker() for _ in range(min(workers, len(queue)))))
        await batch(keys)
        await batch(list(self.fusions))

    async def process(self, key):
        try:
            from .scene_profiles import policy, slot_analysis
        except ImportError:
            from scene_profiles import policy, slot_analysis
        p = self.plugin
        qq, scene, generation = key
        current = policy(p)
        cfg = p.config
        now = int(time.time())
        if (generation != p._user_generation(qq) or qq not in p._stats or not p._enabled()
                or not all(cfg.get(k, True) for k in ('active_refresh_enabled','llm_tags','passive_collect','store_quotes'))
                or (scene != 'group' and not (current[1] and current[4] and cfg.get('store_private_quotes',True)))
                or (scene == 'fused' and not current[2]) or p._is_long_banned(qq, now)):
            self.discard(key)
            return
        if key in self.retries and self.retries[key][1] > time.monotonic():
            return
        slots = (p._tags_cache.get(qq) or {}).get('slots') or {}
        slot = slots.get(scene) or {}
        stats = {}
        if scene == 'fused':
            if key not in self.fusions:
                return
            material = summaries(slots, current)
            if len(material) != 2:
                self.discard(key)
                return
            self.fusions.discard(key)
        else:
            if p._activity_pending.get(key, 0) < cfg['active_refresh_messages']:
                return
            last = max(safe_timestamp(slot.get('time'), now), safe_timestamp(slot.get('refresh_time'), now))
            if key not in self.retries and 0 <= now-last < cfg['active_refresh_interval']:
                return
            async with p._store_lock:
                if generation != p._user_generation(qq) or qq not in p._stats:
                    self.discard(key)
                    return
                p._apply_quote_retention_locked(now, qq=qq)
                material = [q for q in p._quotes.get(qq, []) if quote_scene(q)==scene and p._quote_available(q,now)]
                st = p._stats[qq]
                if scene == 'group':
                    material = p._external_group_materials(st, material)
                    stats['g_count'] = max(st.get('g_count',0), st.get('platform_history_count',0))
                else:
                    stats['p_count'] = st.get('p_count',0)
                stats.update(behavior_days=copy.deepcopy(st.get('behavior_days',{})), g_last=st.get('g_last',0), p_last=st.get('p_last',0))
                if not material:
                    self.discard(key)
                    return
                p._activity_pending.pop(key, None)
        self.running += 1
        try:
            result = await slot_analysis(p, qq, scene, material, stats, [], current, generation,
                                         force_refresh=True, background=True, retry=key in self.retries,
                                         umo=self.origins.get(key, ''))
        finally:
            self.running -= 1
        if generation != p._user_generation(qq):
            return
        if result in ('error','empty'):
            self.retry(key)
        else:
            self.retries.pop(key, None)
