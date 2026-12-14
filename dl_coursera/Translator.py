import concurrent.futures
import html as html_lib
import json
import logging
import os
import re
import time
from urllib.parse import urlparse

import bs4
import requests
from tqdm import tqdm


def normalize_lang(lang):
    return lang.strip().lower().replace('_', '-')


DEFAULT_TRANSLATE_CONFIG_FILENAME = 'translate_config.json'


def load_translate_config(config_path=None):
    """Load OpenAI translation settings from a local JSON file.

    If *config_path* is explicitly provided and does not exist, raises
    FileNotFoundError. Otherwise looks for DL_COURSERA_TRANSLATE_CONFIG or
    ./translate_config.json and returns an empty dict if not found.
    """
    explicit = bool(config_path)
    path = (
        config_path
        or os.environ.get('DL_COURSERA_TRANSLATE_CONFIG')
        or DEFAULT_TRANSLATE_CONFIG_FILENAME
    )
    if not os.path.isfile(path):
        if explicit:
            raise FileNotFoundError(f'Translate config file not found: {path}')
        return {}

    with open(path, 'r', encoding='UTF-8') as ifs:
        raw = json.load(ifs)
    if not isinstance(raw, dict):
        raise ValueError(f'Translate config must be a JSON object: {path}')

    def _pick(*keys):
        for k in keys:
            val = raw.get(k)
            if val is not None and val != '':
                return val
        return None

    cfg = {}
    base_url = _pick('base_url', 'openai_base_url')
    if base_url is not None:
        cfg['base_url'] = str(base_url).strip()
    api_key = _pick('api_key', 'openai_api_key')
    if api_key is not None:
        cfg['api_key'] = str(api_key).strip()
    model = _pick('model', 'openai_model')
    if model is not None:
        cfg['model'] = str(model).strip()
    workers = _pick('workers', 'translate_workers')
    if workers is not None:
        cfg['workers'] = int(workers)
    target_lang = _pick('target_lang', 'translate_to')
    if target_lang is not None:
        cfg['target_lang'] = str(target_lang).strip()
    return cfg


def normalize_chat_completions_url(base_url):
    url = (base_url or '').strip().rstrip('/')
    if not url:
        url = 'https://api.openai.com/v1'
    if url.endswith('/chat/completions'):
        return url
    return url + '/chat/completions'


def _is_local_url(url):
    try:
        host = (urlparse(url).hostname or '').lower()
    except ValueError:
        return False
    return host in ('localhost', '127.0.0.1', '::1', '0.0.0.0')


def _extract_json_object(text):
    text = text.strip()
    if text.startswith('```'):
        text = re.sub(r'^```[a-zA-Z0-9_-]*\s*', '', text)
        text = re.sub(r'\s*```$', '', text)
        text = text.strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    start = text.find('{')
    end = text.rfind('}')
    if start != -1 and end != -1 and end > start:
        return json.loads(text[start : end + 1])

    raise ValueError('No valid JSON object found in model response')


def _is_already_target_language(texts, target_lang):
    """Conservative check to avoid wasting tokens when content is already Chinese."""
    norm = normalize_lang(target_lang)
    if not norm.startswith('zh'):
        return False

    combined = ''.join(texts)
    # Remove placeholder tokens before counting characters.
    combined = re.sub(r'\[\[KEEP_\d+\]\]', '', combined)
    cjk = len(re.findall(r'[\u4e00-\u9fff]', combined))
    latin = len(re.findall(r'[A-Za-zÀ-ÖØ-öø-ÿ]', combined))
    total = cjk + latin
    if total < 20:
        return False
    return (cjk / total) >= 0.55


class OpenAICompatibleTranslator:
    """Translator backed by any OpenAI-compatible Chat Completions API."""

    _MAX_ATTEMPTS = 5
    _MAX_BACKOFF = 60
    _TIMEOUT = (30, 180)

    def __init__(
        self,
        *,
        base_url=None,
        api_key=None,
        model=None,
        temperature=0.2,
    ):
        self.base_url = normalize_chat_completions_url(
            base_url or os.environ.get('OPENAI_BASE_URL') or 'https://api.openai.com/v1'
        )
        self.api_key = (
            api_key if api_key is not None else os.environ.get('OPENAI_API_KEY', '')
        ).strip()
        self.model = (model or os.environ.get('OPENAI_MODEL') or 'gpt-4o-mini').strip()
        self.temperature = temperature

        if not self.api_key and not _is_local_url(self.base_url):
            raise ValueError(
                'OpenAI API key is required. Pass --openai-api-key or set OPENAI_API_KEY.'
            )

    def _call_chat_completions(self, messages):
        headers = {'Content-Type': 'application/json'}
        if self.api_key:
            headers['Authorization'] = f'Bearer {self.api_key}'

        payload = {
            'model': self.model,
            'messages': messages,
            'temperature': self.temperature,
        }

        for attempt in range(1, self._MAX_ATTEMPTS + 1):
            try:
                resp = requests.post(
                    self.base_url,
                    headers=headers,
                    json=payload,
                    timeout=self._TIMEOUT,
                )
                if resp.status_code in (429, 500, 502, 503, 504):
                    raise requests.exceptions.HTTPError(
                        f'HTTP {resp.status_code}: {resp.text[:300]}', response=resp
                    )
                resp.raise_for_status()
                data = resp.json()
                content = data['choices'][0]['message']['content']
                if isinstance(content, list):
                    content = ''.join(
                        part.get('text', '')
                        for part in content
                        if isinstance(part, dict)
                    )
                if not isinstance(content, str) or not content.strip():
                    raise ValueError('Empty completion content from model')
                return content.strip()
            except (
                requests.exceptions.RequestException,
                ValueError,
                KeyError,
                IndexError,
            ) as e:
                status = getattr(getattr(e, 'response', None), 'status_code', None)
                if status is not None and 400 <= status < 500 and status != 429:
                    raise
                if attempt == self._MAX_ATTEMPTS:
                    raise
                delay = min(self._MAX_BACKOFF, 2**attempt)
                logging.warning(
                    '[translate attempt %d/%d failed, retry in %ds] %r',
                    attempt,
                    self._MAX_ATTEMPTS,
                    delay,
                    e,
                )
                time.sleep(delay)

    def _translate_single_fallback(
        self, text, *, target_lang, src_lang=None, context=None, content_kind='subtitle'
    ):
        src_hint = f' from {src_lang}' if src_lang else ''
        ctx_hint = f' Course context: {context}.' if context else ''
        system_prompt = (
            f'You are a professional technical translator translating {content_kind} '
            f'content{src_hint} into {target_lang}.{ctx_hint} '
            'Preserve any placeholder tokens like [[KEEP_0]] exactly as-is. '
            'Output ONLY the translated text without explanations or quotes.'
        )
        return self._call_chat_completions(
            [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': text},
            ]
        )

    def translate_batch(
        self,
        items,
        *,
        target_lang,
        src_lang=None,
        context=None,
        content_kind='subtitle',
    ):
        if not items:
            return []

        src_hint = f' from {src_lang}' if src_lang else ''
        ctx_hint = f' Course context: {context}.' if context else ''
        if content_kind == 'subtitle':
            kind_rules = (
                'These are consecutive video subtitle cues. Use surrounding cues for '
                'context when a sentence spans multiple cues, but keep each cue '
                'concise, natural, and strictly aligned with its own id.'
            )
        else:
            kind_rules = (
                'These are blocks of course reading/quiz material. Keep technical '
                'terminology accurate, natural, and clear.'
            )

        system_prompt = (
            f'You are a professional technical translator translating Coursera '
            f'{content_kind} content{src_hint} into {target_lang}.{ctx_hint}\n'
            f'{kind_rules}\n'
            'Rules:\n'
            '1. Return ONLY a valid JSON object with the exact schema: '
            '{"items": [{"id": 0, "text": "..."}, ...]}.\n'
            '2. Keep the exact same number of items and exact same integer ids. '
            'Never merge, split, skip, or reorder items.\n'
            '3. Preserve any placeholder tokens such as [[KEEP_0]], [[KEEP_1]] '
            'verbatim in their appropriate positions.\n'
            '4. Do not wrap the JSON in markdown fences or add extra commentary.'
        )

        user_payload = json.dumps(
            {'items': [{'id': idx, 'text': t} for idx, t in enumerate(items)]},
            ensure_ascii=False,
        )

        try:
            raw = self._call_chat_completions(
                [
                    {'role': 'system', 'content': system_prompt},
                    {'role': 'user', 'content': user_payload},
                ]
            )
            parsed = _extract_json_object(raw)
            out_items = parsed.get('items')
            if not isinstance(out_items, list) or len(out_items) != len(items):
                raise ValueError(
                    f'Mismatched item count: expected {len(items)}, got {len(out_items) if isinstance(out_items, list) else type(out_items)}'
                )
            by_id = {}
            for entry in out_items:
                if not isinstance(entry, dict):
                    raise ValueError('Item entry is not a JSON object')
                idx = int(entry['id'])
                txt = entry['text']
                if not isinstance(txt, str):
                    raise ValueError(f'Non-string text for id={idx}')
                by_id[idx] = txt.strip()
            if len(by_id) != len(items) or any(
                i not in by_id for i in range(len(items))
            ):
                raise ValueError('Missing or duplicate ids in model response')
            return [by_id[i] for i in range(len(items))]
        except Exception as e:
            if len(items) == 1:
                logging.warning(
                    '[translate_batch] JSON parse failed for single item, falling back to plain text: %r',
                    e,
                )
                return [
                    self._translate_single_fallback(
                        items[0],
                        target_lang=target_lang,
                        src_lang=src_lang,
                        context=context,
                        content_kind=content_kind,
                    )
                ]
            mid = len(items) // 2
            logging.warning(
                '[translate_batch] batch of %d failed (%r); splitting into %d + %d',
                len(items),
                e,
                mid,
                len(items) - mid,
            )
            left = self.translate_batch(
                items[:mid],
                target_lang=target_lang,
                src_lang=src_lang,
                context=context,
                content_kind=content_kind,
            )
            right = self.translate_batch(
                items[mid:],
                target_lang=target_lang,
                src_lang=src_lang,
                context=context,
                content_kind=content_kind,
            )
            return left + right


def _chunk_items(items, max_items, max_chars):
    batch = []
    char_count = 0
    for item in items:
        item_len = len(item)
        if batch and (len(batch) >= max_items or char_count + item_len > max_chars):
            yield batch
            batch = []
            char_count = 0
        batch.append(item)
        char_count += item_len
    if batch:
        yield batch


# ---------------------------------------------------------------------------
# SRT parsing, bilingual rendering, and file translation
# ---------------------------------------------------------------------------

_SRT_TIMING_RE = re.compile(
    r'^\d{1,2}:\d{2}:\d{2}[,\.]\d{3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,\.]\d{3}'
)


def parse_srt(content):
    content = content.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
    raw_blocks = re.split(r'\n\s*\n', content.strip())
    cues = []
    for block in raw_blocks:
        lines = [line.rstrip() for line in block.split('\n')]
        lines = [line for line in lines if line != '' or len(lines) > 2]
        if not lines:
            continue
        timing_idx = None
        for idx, line in enumerate(lines[:3]):
            if _SRT_TIMING_RE.match(line.strip()):
                timing_idx = idx
                break
        if timing_idx is None:
            continue
        index_str = (
            lines[timing_idx - 1].strip() if timing_idx > 0 else str(len(cues) + 1)
        )
        timing = lines[timing_idx].strip()
        text = '\n'.join(lines[timing_idx + 1 :]).strip()
        cues.append({'index': index_str, 'timing': timing, 'text': text})
    return cues


def format_bilingual_srt(cues, translations):
    blocks = []
    for i, (cue, trans) in enumerate(zip(cues, translations), start=1):
        index_str = cue['index'] or str(i)
        orig = cue['text'].strip()
        trans_clean = (trans or '').strip()
        if not orig and not trans_clean:
            body = ''
        elif not trans_clean or trans_clean == orig:
            body = orig
        elif not orig:
            body = trans_clean
        else:
            body = f'{trans_clean}\n{orig}'
        blocks.append(f'{index_str}\n{cue["timing"]}\n{body}')
    return '\n\n'.join(blocks) + ('\n' if blocks else '')


def translate_srt_file(
    translator,
    *,
    src,
    dst,
    target_lang,
    src_lang=None,
    context=None,
    force=False,
):
    if not force and os.path.isfile(dst) and os.path.getsize(dst) > 0:
        logging.info('skip existing translated subtitle: %s', dst)
        return False

    with open(src, 'r', encoding='UTF-8', errors='replace') as ifs:
        content = ifs.read()

    cues = parse_srt(content)
    if not cues:
        logging.warning('empty or unparseable srt file: %s', src)
        return False

    non_empty_indices = [i for i, c in enumerate(cues) if c['text'].strip()]
    texts = [cues[i]['text'] for i in non_empty_indices]

    translations = [''] * len(cues)
    if texts and not _is_already_target_language(texts, target_lang):
        translated_texts = []
        for batch in _chunk_items(texts, max_items=30, max_chars=3000):
            translated_texts.extend(
                translator.translate_batch(
                    batch,
                    target_lang=target_lang,
                    src_lang=src_lang,
                    context=context,
                    content_kind='subtitle',
                )
            )
        for idx, tr in zip(non_empty_indices, translated_texts):
            translations[idx] = tr
    else:
        for idx in non_empty_indices:
            translations[idx] = cues[idx]['text']

    out_content = format_bilingual_srt(cues, translations)
    os.makedirs(os.path.dirname(dst) or '.', exist_ok=True)
    tmp = dst + '.part'
    with open(tmp, 'w', encoding='UTF-8') as ofs:
        ofs.write(out_content)
    os.replace(tmp, dst)
    logging.info('translated subtitle: %s -> %s', src, dst)
    return True


# ---------------------------------------------------------------------------
# HTML bilingual reading/quiz translation
# ---------------------------------------------------------------------------

_BLOCK_TAGS = {
    'p',
    'h1',
    'h2',
    'h3',
    'h4',
    'h5',
    'h6',
    'th',
    'td',
    'li',
    'blockquote',
    'figcaption',
}

_INLINE_APPEND_TAGS = {'td', 'th', 'li'}

_BILINGUAL_HTML_STYLE = """
    .dl-lang-bar {
      position: sticky;
      top: 0;
      z-index: 100;
      display: flex;
      justify-content: flex-end;
      gap: 6px;
      padding: 8px 0 10px 0;
      margin-bottom: 12px;
      background: rgba(255, 255, 255, 0.95);
      border-bottom: 1px solid #e5e7eb;
    }
    .dl-lang-bar button {
      border: 1px solid #d1d5db;
      background: #ffffff;
      color: #374151;
      border-radius: 4px;
      padding: 4px 10px;
      font-size: 13px;
      cursor: pointer;
    }
    .dl-lang-bar button.active {
      background: #2563eb;
      color: #ffffff;
      border-color: #2563eb;
    }
    .dl-trans {
      margin: 0.25em 0 1em 0;
      padding: 0.4em 0.75em;
      border-left: 3px solid #3b82f6;
      background: #f8fafc;
      color: #111827;
      line-height: 1.65;
      font-family: "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif;
    }
    .dl-trans-heading {
      font-weight: 600;
      font-size: 1.05em;
    }
    .dl-trans-inline {
      margin: 0.25em 0 0.25em 0;
      padding: 0.25em 0.55em;
      font-size: 0.96em;
    }
    body.dl-mode-trans .dl-orig-block {
      display: none !important;
    }
    body.dl-mode-orig .dl-trans {
      display: none !important;
    }
"""

_BILINGUAL_HTML_SCRIPT = """
  document.addEventListener('DOMContentLoaded', function () {
    var buttons = document.querySelectorAll('.dl-lang-bar button[data-mode]');
    function setMode(mode) {
      document.body.classList.remove('dl-mode-bilingual', 'dl-mode-trans', 'dl-mode-orig');
      document.body.classList.add('dl-mode-' + mode);
      for (var i = 0; i < buttons.length; i++) {
        buttons[i].classList.toggle('active', buttons[i].getAttribute('data-mode') === mode);
      }
    }
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].addEventListener('click', function () {
        setMode(this.getAttribute('data-mode'));
      });
    }
    setMode('bilingual');
  });
"""


def _is_math_span(tag):
    if not isinstance(tag, bs4.Tag) or tag.name != 'span':
        return False
    for attr in ('hasmath', 'hasMath'):
        val = tag.get(attr)
        if val is not None and str(val).lower() == 'true':
            return True
    return False


def _extract_block_with_placeholders(tag):
    """Extract readable text from an HTML tag while preserving math & inline code."""
    placeholders = {}
    counter = [0]

    def _walk(node):
        if isinstance(node, bs4.Comment):
            return ''
        if isinstance(node, bs4.NavigableString):
            return str(node)
        if not isinstance(node, bs4.Tag):
            return ''
        if node.name in ('img', 'input', 'script', 'style', 'svg', 'iframe'):
            return ''
        if _is_math_span(node) or node.name == 'code':
            token = f'[[KEEP_{counter[0]}]]'
            counter[0] += 1
            placeholders[token] = str(node)
            return f' {token} '
        if node.name == 'br':
            return '\n'
        return ''.join(_walk(child) for child in node.children)

    text = _walk(tag)
    text = re.sub(r'[ \t\u00a0]+', ' ', text)
    text = re.sub(r' *\n *', '\n', text).strip()
    return text, placeholders


def _has_translatable_words(text):
    cleaned = re.sub(r'\[\[KEEP_\d+\]\]', '', text)
    return bool(
        re.search(r'[A-Za-zÀ-ÖØ-öø-ÿ\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]', cleaned)
    )


def _restore_placeholders_as_html(translated_text, placeholders):
    escaped = html_lib.escape(translated_text, quote=False)
    escaped = escaped.replace('\n', '<br/>')
    for token, raw_html in placeholders.items():
        escaped = escaped.replace(html_lib.escape(token, quote=False), raw_html)
    return escaped


def _collect_html_blocks(container):
    blocks = []
    for tag in container.find_all(_BLOCK_TAGS):
        if tag.name == 'p' and 'asset' in (tag.get('class') or []):
            continue
        if tag.find_parent(['pre', 'code', 'script', 'style']):
            continue
        # Skip container blocks that hold nested translatable block tags
        # (e.g. <li><p>...</p></li> or <td><p>...</p></td>) to avoid duplicates.
        if tag.find(_BLOCK_TAGS):
            continue
        text, placeholders = _extract_block_with_placeholders(tag)
        if not _has_translatable_words(text):
            continue
        blocks.append((tag, text, placeholders))
    return blocks


def translate_html_content(
    translator,
    html_text,
    *,
    target_lang,
    src_lang=None,
    context=None,
):
    soup = bs4.BeautifulSoup(html_text, 'html.parser')
    container = soup.find('div', class_='content-container') or soup.body or soup

    title_tag = soup.find('title')
    title_text = title_tag.get_text(strip=True) if title_tag else ''
    has_title = bool(title_text and _has_translatable_words(title_text))

    blocks = _collect_html_blocks(container)
    texts_to_translate = []
    if has_title:
        texts_to_translate.append(title_text)
    texts_to_translate.extend(b[1] for b in blocks)

    if not texts_to_translate:
        return str(soup)

    if _is_already_target_language(texts_to_translate, target_lang):
        return str(soup)

    translated = []
    for batch in _chunk_items(texts_to_translate, max_items=20, max_chars=4000):
        translated.extend(
            translator.translate_batch(
                batch,
                target_lang=target_lang,
                src_lang=src_lang,
                context=context,
                content_kind='reading material',
            )
        )

    offset = 0
    if has_title:
        tr_title = translated[0].strip()
        if tr_title and tr_title != title_text:
            title_tag.string = f'{tr_title} | {title_text}'
        offset = 1

    for (tag, orig_text, placeholders), tr_text in zip(blocks, translated[offset:]):
        tr_clean = tr_text.strip()
        if not tr_clean or tr_clean == orig_text:
            continue

        restored_html = _restore_placeholders_as_html(tr_clean, placeholders)
        frag = bs4.BeautifulSoup(restored_html, 'html.parser')

        tr_div = soup.new_tag('div')
        classes = ['dl-trans']
        if tag.name in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
            classes.append('dl-trans-heading')
        if tag.name in _INLINE_APPEND_TAGS:
            classes.append('dl-trans-inline')
        tr_div['class'] = classes
        for child in list(frag.contents):
            tr_div.append(child)

        if tag.name in _INLINE_APPEND_TAGS:
            # Wrap original inline nodes so "only translation" toggle can hide them cleanly.
            orig_span = soup.new_tag('span')
            orig_span['class'] = ['dl-orig-block']
            for child in list(tag.contents):
                orig_span.append(child)
            tag.append(orig_span)
            tag.append(tr_div)
        else:
            existing_classes = list(tag.get('class') or [])
            if 'dl-orig-block' not in existing_classes:
                existing_classes.append('dl-orig-block')
            tag['class'] = existing_classes
            tag.insert_after(tr_div)

    # Inject bilingual styling & view switcher.
    if soup.head is not None:
        style_tag = soup.new_tag('style')
        style_tag.string = _BILINGUAL_HTML_STYLE
        soup.head.append(style_tag)

        script_tag = soup.new_tag('script')
        script_tag.string = _BILINGUAL_HTML_SCRIPT
        soup.head.append(script_tag)

    bar_html = (
        '<div class="dl-lang-bar">'
        '<button type="button" data-mode="bilingual" class="active">双语</button>'
        '<button type="button" data-mode="trans">仅译文</button>'
        '<button type="button" data-mode="orig">仅原文</button>'
        '</div>'
    )
    bar_tag = bs4.BeautifulSoup(bar_html, 'html.parser').div
    container.insert(0, bar_tag)

    return str(soup)


def translate_html_file(
    translator,
    *,
    src,
    dst,
    target_lang,
    src_lang=None,
    context=None,
    force=False,
):
    if not force and os.path.isfile(dst) and os.path.getsize(dst) > 0:
        logging.info('skip existing translated html: %s', dst)
        return False

    with open(src, 'r', encoding='UTF-8', errors='replace') as ifs:
        html_text = ifs.read()

    out_html = translate_html_content(
        translator,
        html_text,
        target_lang=target_lang,
        src_lang=src_lang,
        context=context,
    )

    os.makedirs(os.path.dirname(dst) or '.', exist_ok=True)
    tmp = dst + '.part'
    with open(tmp, 'w', encoding='UTF-8') as ofs:
        ofs.write(out_html)
    os.replace(tmp, dst)
    logging.info('translated html: %s -> %s', src, dst)
    return True


# ---------------------------------------------------------------------------
# Local directory discovery (for --translate-only) & batch runner
# ---------------------------------------------------------------------------

_SRT_NAME_RE = re.compile(r'^(\d+@)(?:\.([A-Za-z]{2,3}(?:[-_][A-Za-z0-9]+)?))?\.srt$')
_HTML_LANG_RE = re.compile(r'\.[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]+)?\.html$')


def discover_local_translation_tasks(root_dir, target_lang):
    """Scan an already-downloaded directory tree for .srt and .html files to translate."""
    root_dir = os.path.abspath(root_dir)
    target_norm = normalize_lang(target_lang)
    tasks = []

    for dirpath, dirnames, filenames in os.walk(root_dir):
        dirnames[:] = sorted(
            d for d in dirnames if d not in ('.cache', 'resource', '__pycache__')
        )
        filenames = sorted(filenames)
        rel_ctx = os.path.relpath(dirpath, root_dir)

        # Group .srt files by video prefix (e.g. "01@")
        srt_groups = {}
        for fname in filenames:
            m = _SRT_NAME_RE.match(fname)
            if not m:
                continue
            prefix, lang = m.group(1), m.group(2)
            srt_groups.setdefault(prefix, []).append((lang, fname))

        for prefix, entries in sorted(srt_groups.items()):
            langs_map = {}
            generic = None
            for lang, fname in entries:
                if lang is None:
                    generic = fname
                else:
                    langs_map[normalize_lang(lang)] = (lang, fname)

            if target_norm in langs_map:
                # Target subtitle already exists (official or previously translated).
                dst_path = os.path.join(dirpath, f'{prefix}.{target_lang}.srt')
                # Still include if we want --force-translate to know? Only if another source exists.
                other_keys = [k for k in langs_map if k != target_norm]
                if not other_keys and generic is None:
                    continue
                if 'en' in langs_map and target_norm != 'en':
                    src_lang, src_name = langs_map['en']
                elif generic is not None:
                    src_lang, src_name = None, generic
                else:
                    src_lang, src_name = langs_map[other_keys[0]]
                tasks.append(
                    {
                        'type': 'srt',
                        'src': os.path.join(dirpath, src_name),
                        'dst': dst_path,
                        'src_lang': src_lang,
                        'dst_lang': target_lang,
                        'context': rel_ctx,
                    }
                )
                continue

            if 'en' in langs_map:
                src_lang, src_name = langs_map['en']
            elif generic is not None:
                src_lang, src_name = None, generic
            elif langs_map:
                first_key = sorted(langs_map.keys())[0]
                src_lang, src_name = langs_map[first_key]
            else:
                continue

            tasks.append(
                {
                    'type': 'srt',
                    'src': os.path.join(dirpath, src_name),
                    'dst': os.path.join(dirpath, f'{prefix}.{target_lang}.srt'),
                    'src_lang': src_lang,
                    'dst_lang': target_lang,
                    'context': rel_ctx,
                }
            )

        # Discover original .html files (skip portal index.html and language-tagged *.zh-CN.html)
        for fname in filenames:
            if not fname.endswith('.html') or fname == 'index.html':
                continue
            if _HTML_LANG_RE.search(fname):
                continue
            stem = fname[:-5]
            tasks.append(
                {
                    'type': 'html',
                    'src': os.path.join(dirpath, fname),
                    'dst': os.path.join(dirpath, f'{stem}.{target_lang}.html'),
                    'src_lang': None,
                    'dst_lang': target_lang,
                    'context': rel_ctx,
                }
            )

    return tasks


def run_translation_tasks(
    translator,
    tasks,
    *,
    force=False,
    max_workers=2,
):
    if not tasks:
        return []

    # Filter out tasks whose source file does not exist (e.g. failed subtitle download)
    runnable = []
    for task in tasks:
        if not os.path.isfile(task['src']):
            logging.warning(
                'translation source file not found, skipping: %s', task['src']
            )
            continue
        runnable.append(task)

    if not runnable:
        return []

    failures = []

    def _run_one(task):
        if task['type'] == 'srt':
            return translate_srt_file(
                translator,
                src=task['src'],
                dst=task['dst'],
                target_lang=task['dst_lang'],
                src_lang=task.get('src_lang'),
                context=task.get('context'),
                force=force,
            )
        elif task['type'] == 'html':
            return translate_html_file(
                translator,
                src=task['src'],
                dst=task['dst'],
                target_lang=task['dst_lang'],
                src_lang=task.get('src_lang'),
                context=task.get('context'),
                force=force,
            )
        raise ValueError(f'Unknown translation task type: {task["type"]}')

    workers = max(1, int(max_workers or 1))
    with tqdm(
        desc='Translating...',
        bar_format='{bar:31} [{percentage:3.0f}%] {n_fmt}/{total_fmt} {desc}',
        total=len(runnable),
    ) as bar:
        if workers == 1:
            for task in runnable:
                try:
                    _run_one(task)
                except Exception as e:
                    logging.error('translation failed for %s: %r', task['src'], e)
                    failures.append((task, e))
                bar.update(1)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                future_to_task = {
                    pool.submit(_run_one, task): task for task in runnable
                }
                for future in concurrent.futures.as_completed(future_to_task):
                    task = future_to_task[future]
                    try:
                        future.result()
                    except Exception as e:
                        logging.error('translation failed for %s: %r', task['src'], e)
                        failures.append((task, e))
                    bar.update(1)

    return failures
