import json
import re
from datetime import datetime, timedelta, timezone
from html import unescape

from markdownify import markdownify as md

from common import logger
from common.config import Config
from core.get_ai_result import llm_client

config = Config()

WINDOW_HOURS = 24
MAX_EXCERPT_CHARS = 900
MAX_ITEMS = 400
MAX_OUTPUT_TOKENS = 16000
MAX_STORIES = 30
SKIP_TITLE_PATTERNS = (r'^how to watch\b', r'\b(deal|deals|giveaway)\b.*\$')
INTERNAL_SITES = ('https://ai-news.miniflux', 'https://feeds-status.miniflux')
AI_NEWS_FEED_URL = (config.ai_news_url or '').rstrip('/') + '/rss/ai-news'

# The model never writes URLs. It picks numbered items and writes summaries as JSON;
# this code builds the Markdown and adds the links from the stored Miniflux entries,
# so every link points at the item the summary was written from.
SELECT_PROMPT = (
    "You write a daily news roundup. You get a numbered list of feed items. "
    "Pick the most important and newsworthy stories: choose between 15 and 24 items in total, "
    "spread across several different topics (for example world news, U.S. news, politics, technology, "
    "science, health, business, sports, entertainment). Pick at most 6 sports items. "
    "Each chosen item is its own story: write one or two plain sentences about that one item only. "
    "Only pick two items for the same story if they report the same event. "
    "Skip items that are only listings, previews, live-update pages, opinion columns, advice, "
    "how-to guides, deals or ads. "
    "Reply with JSON only, no other text, in this form: "
    '{"stories": [{"topic": "World news", "item": 12, '
    '"summary": "One or two plain sentences about item 12, using only facts from item 12."}]} '
    "Use only information contained in the item you picked. Do not add facts, numbers, names, dates "
    "or outcomes that are not in that item. Do not guess. Write in English, in plain everyday words. No emoji."
)


def _clean(html):
    text = md(html or '')
    text = re.sub(r'!\[[^\]]*\]\([^)]*\)', ' ', text)
    text = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', text)
    text = unescape(re.sub(r'<[^>]+>', ' ', text))
    text = re.sub(r'\s+', ' ', text).strip()
    if len(text) > MAX_EXCERPT_CHARS:
        text = text[:MAX_EXCERPT_CHARS].rsplit(' ', 1)[0] + ' ...'
    return text


def collect_recent_entries(miniflux_client, hours=WINDOW_HOURS, now=None):
    now = now or datetime.now(timezone.utc)
    since = int((now - timedelta(hours=hours)).timestamp())
    out, offset = [], 0
    while True:
        page = miniflux_client.get_entries(published_after=since, order='published_at',
                                           direction='desc', limit=250, offset=offset)
        batch = page.get('entries') or []
        out.extend(batch)
        offset += len(batch)
        if not batch or offset >= int(page.get('total') or 0):
            break
    kept, seen, skipped = [], set(), 0
    for e in out:
        feed = e.get('feed') or {}
        if (feed.get('site_url') or '').rstrip('/') in INTERNAL_SITES:
            continue
        if any(re.search(p, e.get('title') or '', re.I) for p in SKIP_TITLE_PATTERNS):
            skipped += 1
            continue
        key = (e.get('url') or '').split('#')[0] or ('id:%s' % e.get('id'))
        tkey = re.sub(r'\W+', ' ', (e.get('title') or '').lower()).strip()
        if key in seen or (tkey and tkey in seen):
            continue
        seen.add(key)
        if tkey:
            seen.add(tkey)
        kept.append(e)
    if skipped:
        logger.info('Skipped %d listing/deal items' % skipped)
    return kept[:MAX_ITEMS]


def build_input(entries):
    blocks = []
    for i, e in enumerate(entries, 1):
        feed = (e.get('feed') or {}).get('title') or ''
        blocks.append("[%d] Title: %s\nSource: %s\nPublished: %s\nText: %s" % (
            i, (e.get('title') or '').strip(), feed, e.get('published_at') or '',
            _clean(e.get('content'))))
    return '\n\n'.join(blocks)


def parse_selection(text):
    t = (text or '').strip()
    t = re.sub(r'^```(?:json)?\s*|\s*```$', '', t)
    start, end = t.find('{'), t.rfind('}')
    if start < 0 or end < 0:
        raise ValueError('no JSON object in selection response')
    data = json.loads(t[start:end + 1], strict=False)
    stories = data.get('stories') if isinstance(data, dict) else None
    if not isinstance(stories, list):
        raise ValueError('selection response has no stories list')
    return stories


def _label(e):
    return ((e.get('feed') or {}).get('title') or 'source').replace('[', '').replace(']', '')


def render_selection(stories, entries):
    topics, notes, used = {}, {'dropped_bad_items': 0, 'stories': 0}, set()
    for st in stories:
        if not isinstance(st, dict):
            continue
        try:
            idx = int(st.get('item'))
        except (TypeError, ValueError):
            notes['dropped_bad_items'] += 1
            continue
        summary = re.sub(r'\s+', ' ', str(st.get('summary') or '')).strip()
        summary = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', summary)  # no model-written links
        if not (1 <= idx <= len(entries)) or not summary or idx in used:
            notes['dropped_bad_items'] += 1
            continue
        used.add(idx)
        refs = [idx]  # one story = one item, so each link matches its summary
        links = ['[%s](%s)' % (_label(entries[n - 1]), entries[n - 1]['url'])
                 for n in refs if entries[n - 1].get('url')]
        topic = re.sub(r'\s+', ' ', str(st.get('topic') or 'Other news')).strip().strip('#') or 'Other news'
        topics.setdefault(topic, []).append('- %s %s' % (summary, ' '.join(links)))
        notes['stories'] += 1
        if notes['stories'] >= MAX_STORIES:
            break
    out = []
    for topic, bullets in topics.items():
        out.append('### ' + topic)
        out.extend(bullets)
        out.append('')
    return '\n'.join(out).strip(), notes


def generate_daily_news(miniflux_client, hours=WINDOW_HOURS):
    logger.info('Generating daily news roundup (last %d hours)' % hours)
    started = datetime.now(timezone.utc)
    try:
        entries = collect_recent_entries(miniflux_client, hours=hours, now=started)
    except Exception as e:
        logger.error('Could not read recent entries from Miniflux: %s' % e)
        return []
    logger.info('Collected %d recent entries' % len(entries))
    if not entries:
        logger.info('No recent entries; skipping roundup')
        return []

    prompt = (config.ai_news_prompts or {}).get('select') or SELECT_PROMPT
    user = ('Window: items published in the %d hours before %s.\nNumber of items: %d\n\n%s'
            % (hours, started.strftime('%Y-%m-%d %H:%M UTC'), len(entries), build_input(entries)))
    try:
        completion = llm_client.chat.completions.create(
            model=config.llm_model,
            messages=[{"role": "system", "content": prompt},
                      {"role": "user", "content": user}],
            timeout=config.llm_timeout,
            max_tokens=MAX_OUTPUT_TOKENS,
            temperature=0.2,
            response_format={"type": "json_object"},
            **config.llm_extra_params,
        )
        raw = (completion.choices[0].message.content or '').strip()
        finish = completion.choices[0].finish_reason
        usage = completion.usage.model_dump() if completion.usage else {}
        logger.info('LLM finish_reason: %s' % finish)
        logger.info('LLM usage: %s' % json.dumps(usage))
    except Exception as e:
        logger.error('Error generating daily news: %s' % e)
        return []
    try:
        stories = parse_selection(raw)
    except Exception as e:
        logger.error('Could not parse the model selection (%s); not publishing' % e)
        with open('roundup_failed_%s.txt' % started.strftime('%Y%m%d-%H%M'), 'w') as f:
            f.write(raw)
        return []
    text, notes = render_selection(stories, entries)
    notes['finish'] = finish
    logger.info('Roundup selection: %s' % json.dumps(notes))
    if not text:
        logger.error('Roundup empty after selection; not publishing')
        return []

    header = "_Roundup of %d items published in the %d hours before %s CT._\n\n" % (
        len(entries), hours, datetime.now().strftime('%b %d, %Y %I:%M %p'))
    record = {
        'generated_at': datetime.now().astimezone().isoformat(),
        'date': datetime.now().strftime('%Y-%m-%d'),
        'window_hours': hours,
        'entry_count': len(entries),
        'model': config.llm_model,
        'usage': usage,
        'selection': notes,
        'raw_model_output': raw,
        'sources': [{'n': i, 'id': e.get('id'), 'title': e.get('title'), 'url': e.get('url'),
                     'feed': (e.get('feed') or {}).get('title'), 'text': _clean(e.get('content'))}
                    for i, e in enumerate(entries, 1)],
        'content': header + text,
    }
    with open('roundup_sources_%s.json' % started.strftime('%Y%m%d-%H%M'), 'w') as f:
        json.dump(record, f, indent=2, ensure_ascii=False)
    with open('ai_news.json', 'w') as f:
        json.dump(record['content'], f, indent=2, ensure_ascii=False)
    logger.info('Generated daily news roundup successfully')

    try:
        feeds = miniflux_client.get_feeds()
        fid = next((f['id'] for f in feeds if f.get('feed_url') == AI_NEWS_FEED_URL), None)
        if fid:
            miniflux_client.refresh_feed(fid)
            logger.info('Refreshed the ai_news feed in Miniflux (feed %s)' % fid)
        else:
            logger.warning('ai_news feed %s is not subscribed in Miniflux yet' % AI_NEWS_FEED_URL)
    except Exception as e:
        logger.error('Could not refresh the ai_news feed: %s' % e)
    return entries

