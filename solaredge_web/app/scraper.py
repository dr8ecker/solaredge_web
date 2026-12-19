# Copyright (c) 2026 8ecker.de
"""Read quantities from rendered cards, SVG text and visible hover tooltips."""

import asyncio
import logging
import re
import unicodedata
from datetime import date, datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from .diagnostics import dashboard_wait
from .discovery import KEYWORDS
from .models import DayEnergy, ScrapeResult
from .parser import ValueParser, ParseError, Quantity
from .selectors import SELECTORS, unique

LOGGER = logging.getLogger(__name__)

ENERGY_SELECTORS = {
    name: ','.join(SELECTORS[name]) for name in ('kpis', 'production_card', 'consumption_card', 'chart')
}
ENERGY_QUANTITY = r"/\d[\d.,\s]*\s*(?:kWh|MWh|Wh)(?!\/)/i"
VISIBLE_ELEMENT = "el => Boolean(el && el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden')"

RESOLVE_ENERGY_SCOPE = r"""(name, selectors) => {
  const visible = VISIBLE_ELEMENT;
  const matches = Array.from(document.querySelectorAll(selectors[name]));
  const rendered = matches.filter(visible);
  if (rendered.length > 1) return {status: 'ambiguous'};
  let node = rendered[0], selector;
  if (!node && name === 'production_card') {
    const anchors = Array.from(document.querySelectorAll(selectors.consumption_card)).filter(visible);
    if (anchors.length === 1) {
      const [consumption] = anchors;
      const siblings = Array.from(consumption.parentElement.children);
      const chart = consumption.closest(selectors.chart);
      const candidates = new Set([...siblings, ...(chart?.querySelectorAll('[id^="distribution-component-"]') || [])]);
      const production = Array.from(candidates).filter(el => {
        if (el === consumption || el.contains(consumption) || !visible(el)) return false;
        const text = (el.innerText || '').trim();
        const title = text.split(/[\r\n]|\s+(?=[+-]?\d)/, 1)[0]
          .replace(/\s*[ⓘℹ]\uFE0F?\s*$/u, '').normalize('NFKC').trim();
        return /^(Erzeugung|Produktion|Production|Solar Production)$/i.test(title) && ENERGY_QUANTITY.test(text);
      });
      if (production.length > 1) return {status: 'ambiguous'};
      node = production[0];
      if (siblings.includes(node)) {
        selector = ':has(> ' + selectors.consumption_card + ') > :nth-child(' + (siblings.indexOf(node) + 1) + ')';
      }
    }
  }
  if (!node) return {status: matches.length ? 'hidden' : 'missing'};
  if (node.id && document.querySelectorAll('#' + CSS.escape(node.id)).length === 1) {
    selector = '#' + CSS.escape(node.id);
  }
  const scoped = selector ? document.querySelectorAll(selector) : [];
  if (scoped.length !== 1 || scoped[0] !== node) return {status: 'ambiguous'};
  return {node, selector};
}""".replace('VISIBLE_ELEMENT', VISIBLE_ELEMENT).replace('ENERGY_QUANTITY', ENERGY_QUANTITY)

ENERGY_UI_STATE = r"""({refreshRequired, selectors}) => {
  const visible = VISIBLE_ELEMENT;
  const resolve = SCOPE_RESOLVER;
  const scopes = Object.fromEntries(['kpis', 'production_card', 'consumption_card'].map(name => {
    const {node, status} = resolve(name, selectors);
    return [name, status ?? (ENERGY_QUANTITY.test(node.innerText) ? 'energy_visible' : 'energy_missing')];
  }));
  const busy = Array.from(document.querySelectorAll('[role=progressbar],[aria-busy=true]')).filter(visible);
  const transition = window.__seEnergyChange;
  return {
    scopes,
    visible_busy_count: busy.length,
    period_refresh_required: refreshRequired,
    period_refresh_seen: refreshRequired && Boolean(transition?.seen),
    period_refresh_settled: refreshRequired && Boolean(transition?.seen && performance.now() - transition.last > 1000),
  };
}""".replace('SCOPE_RESOLVER', RESOLVE_ENERGY_SCOPE).replace('VISIBLE_ELEMENT', VISIBLE_ELEMENT).replace(
    'ENERGY_QUANTITY', ENERGY_QUANTITY)

# Find hover targets within the verified card. Color identifies rectangles
# only; direction and quantity come from a tooltip.
BAR_POSITIONS = r"""scope => {
  const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
  const all = Array.from(scope.querySelectorAll('*')).slice(0, 300);
  const labels = all.filter(el => visible(el) && /^\d+(?:[.,]\d+)?\s*%$/.test(el.innerText?.trim() || ''));
  const bounds = scope.getBoundingClientRect();
  const targets = new Map();
  const painted = new Set();
  let paintedCount = 0;
  for (const node of all) {
    const svgRect = node instanceof SVGRectElement;
    if (!(node instanceof HTMLElement || svgRect) || !visible(node) || node.closest('[role=tooltip]')) continue;
    const style = getComputedStyle(node), r = node.getBoundingClientRect();
    const gradient = /^(?:repeating-)?linear-gradient\(/.test(style.backgroundImage);
    const color = svgRect ? style.fill : gradient ? style.backgroundImage : style.backgroundColor;
    if (style.opacity === '0' || (svgRect && style.fillOpacity === '0') ||
        ['none', 'transparent', 'rgba(0, 0, 0, 0)'].includes(color) ||
        r.width <= 0 || r.height < 8 || r.height > 48 || r.left < bounds.left - 1 ||
        r.right > bounds.right + 1 || r.top < bounds.top - 1 || r.bottom > bounds.bottom + 1) continue;
    const signature = [r.x, r.y, r.width, r.height].map(value => value.toFixed(2)).join(',');
    painted.add(signature);
    paintedCount++;
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    const hit = document.elementFromPoint(x, y);
    if (!hit || !node.contains(hit)) continue;
    const labelled = targets.get(signature)?.labelled || labels.some(label => node.contains(label));
    targets.set(signature, {r, color, labelled, x, y});
  }
  const boxes = Array.from(targets.values());
  const pairs = [];
  for (let i = 0; i < boxes.length; i++) for (let j = i + 1; j < boxes.length; j++) {
    const a = boxes[i], b = boxes[j];
    if (a.color === b.color || (a.labelled && b.labelled) ||
        Math.abs(a.r.top - b.r.top) > 2 || Math.abs(a.r.height - b.r.height) > 2) continue;
    const [left, right] = a.r.left < b.r.left ? [a, b] : [b, a];
    const gap = right.r.left - left.r.right;
    if (gap < -1 || gap > 3) continue;
    pairs.push([a, b].filter(box => !box.labelled));
  }
  // A percent label on the sole bar must not hide it from the 100% check.
  // An additional painted area also blocks that check if its center cannot be hovered.
  const single = pairs.length === 0 && boxes.length === 1 && painted.size === 1;
  const unlabelled = boxes.filter(box => !box.labelled);
  let selected = [];
  if (single) {
    selected = boxes;
  } else if (pairs.length === 1) {
    selected = pairs[0];
  } else if (pairs.length === 0 && boxes.length === 2) {
    // A gap or layered rendering can prevent pair detection. Probe only these
    // unlabelled targets and require a tooltip to name the missing direction.
    selected = unlabelled;
  }
  return {positions: selected.map(({x, y}) => ({x, y, single})),
          painted: paintedCount, targets: boxes.length, pairs: pairs.length};
}"""


class SolarEdgeScraper:
    def __init__(self, config):
        self.config = config

    @staticmethod
    def normalize_label(text):
        """Keep German/English words stable across visual typography variants."""
        text = unicodedata.normalize('NFKC', text)
        text = re.sub(r'[-\u2010-\u2015\u2212]', ' ', text)
        return ' '.join(text.split()).casefold()

    def energy_key(self, text, allowed):
        normalized = self.normalize_label(text)
        for name, words in (
            ('grid_export_energy', KEYWORDS['grid_export']),
            ('grid_import_energy', KEYWORDS['grid_import']),
            ('self_consumption_energy', KEYWORDS['pv_to_home']),
        ):
            if name in allowed and any(self.normalize_label(word) in normalized for word in words):
                return name
        return None

    async def read_energy_tooltip(self, page, card_name, *, percent=None):
        # Use the same selection for readiness and extraction. Nested role
        # elements can render identical content, while unrelated tooltip
        # content need not belong to this hover.
        matches = await page.wait_for_function(r"""percent => {
          const texts = new Set();
          for (const el of document.querySelectorAll('[role=tooltip]')) {
            if (!el.getClientRects().length || getComputedStyle(el).visibility === 'hidden') continue;
            const text = el.innerText.trim().replace(/\s+/gu, ' ');
            const matches = percent === null ? ENERGY_QUANTITY : text.startsWith(percent + ' ');
            if (matches) texts.add(text);
          }
          return texts.size ? Array.from(texts) : false;
        }""".replace('ENERGY_QUANTITY', ENERGY_QUANTITY + '.test(text)'),
            arg=percent, timeout=5000)
        try:
            texts = await matches.json_value()
        finally:
            await matches.dispose()
        if len(texts) != 1:
            LOGGER.warning('Multiple matching energy tooltips in %s during %s hover',
                           card_name, 'bar' if percent is None else 'percentage')
            raise ParseError('Tooltip is ambiguous', field=card_name)
        return texts[0]

    async def bar_energy(self, page, card, card_name, allowed, total):
        visible_tooltip = page.locator('[role=tooltip]').filter(visible=True).first
        await page.mouse.move(0, 0)
        with dashboard_wait('tooltip_dismiss'):
            await visible_tooltip.wait_for(state='hidden', timeout=5000)
        await card.scroll_into_view_if_needed(timeout=5000)
        scan = await card.evaluate(BAR_POSITIONS)
        positions = scan['positions']
        if not positions:
            LOGGER.warning('Energy bar scan in %s: %s', card_name,
                           {key: scan[key] for key in ('painted', 'targets', 'pairs')})
        parts, fields, unknown = {}, [], 0
        for index in range(len(positions)):
            await page.mouse.move(0, 0)
            with dashboard_wait('tooltip_dismiss'):
                await visible_tooltip.wait_for(state='hidden', timeout=5000)
            current = (await card.evaluate(BAR_POSITIONS))['positions']
            if len(current) != len(positions):
                continue
            position = current[index]
            await page.mouse.move(position['x'], position['y'])
            try:
                text = await self.read_energy_tooltip(page, card_name)
            except PlaywrightTimeoutError:
                continue
            key = self.energy_key(text, allowed)
            if key is None:
                unknown += 1
            else:
                fields.append(key)
                if key in parts:
                    raise ParseError('Multiple bar segments report the same energy direction', field=card_name,
                                     bar_hover_candidate_count=len(positions), bar_tooltip_fields=fields)
                parts[key] = ValueParser.parse(text, 'kWh', field=key)
                if (position['single'] and re.match(r'^\s*100(?:[.,]0+)?\s*%', text)
                        and parts[key].value == total.value):
                    # A sole visible segment, its explicit energy, and the
                    # card total establish the opposite share at UI precision.
                    opposite = (allowed - parts.keys()).pop()
                    parts[opposite] = Quantity(Decimal(0), total.unit, max(total.resolution, parts[key].resolution))
        return parts, len(positions), unknown, fields

    @staticmethod
    def grid_power(text):
        """A single positive, labelled net flow establishes zero opposite flow."""
        groups = []
        for direction in ('grid_import', 'grid_export'):
            words = '|'.join(re.escape(word) for word in sorted(KEYWORDS[direction], key=len, reverse=True))
            groups.append(f'(?P<{direction}>{words})')
        labels = list(re.finditer(r'(?<!\w)(?:' + '|'.join(groups) + r')(?!\w)', text, re.I))
        values = {}
        for label in labels:
            key = label.lastgroup + '_power'
            quantity = ValueParser.PATTERN.match(text[label.end():].lstrip())
            if key in values or quantity is None:
                raise ParseError('Grid direction ambiguous or missing a quantity')
            values[key] = float(ValueParser.parse(quantity.group(), 'W').value)
        if len(values) == 1 and next(iter(values.values())) > 0:
            opposite = ({'grid_import_power', 'grid_export_power'} - values.keys()).pop()
            values[opposite] = 0.0
        return values

    async def begin_transition(self, page):
        # Watch energy content even when the app replaces a whole card.
        await page.evaluate("""selectors => {
          const resolve = SCOPE_RESOLVER;
          window.__seObserver?.disconnect();
          window.__seEnergyChange = {seen:false, last:performance.now()};
          window.__seObserver = new MutationObserver(records => {
            const scopes = ['kpis', 'production_card', 'consumption_card']
              .map(name => resolve(name, selectors).node).filter(Boolean);
            const changed = records.some(({target, addedNodes}) => scopes.some(scope =>
              scope.contains(target) || Array.from(addedNodes).some(node => node.contains(scope))));
            if (changed) {
              window.__seEnergyChange.seen = true;
              window.__seEnergyChange.last = performance.now();
            }
          });
          window.__seObserver.observe(document.body, {childList:true, subtree:true, characterData:true});
        }""".replace('SCOPE_RESOLVER', RESOLVE_ENERGY_SCOPE), ENERGY_SELECTORS)

    async def wait_energy(self, page, *, changed=False):
        args = {'refreshRequired': changed, 'selectors': ENERGY_SELECTORS}
        try:
            with dashboard_wait('energy_ready'):
                await page.wait_for_function("""args => {
              const state = (READ_STATE)(args);
              if (Object.values(state.scopes).some(status => status !== 'energy_visible') ||
                  state.visible_busy_count || (args.refreshRequired && !state.period_refresh_settled)) return false;
              if (args.refreshRequired) window.__seObserver?.disconnect();
              return true;
            }""".replace('READ_STATE', ENERGY_UI_STATE), arg=args, polling=150, timeout=self.config.page_timeout)
        except PlaywrightTimeoutError:
            try:
                state = await asyncio.wait_for(page.evaluate(ENERGY_UI_STATE, args), timeout=2)
            except Exception:
                LOGGER.warning('Energy UI state unavailable')
            else:
                LOGGER.warning('Energy UI state: %s', state)
            raise

    async def energy_card_selector(self, page, name):
        selector = await page.evaluate(
            '({name, selectors}) => (SCOPE_RESOLVER)(name, selectors).selector'.replace('SCOPE_RESOLVER', RESOLVE_ENERGY_SCOPE),
            {'name': name, 'selectors': ENERGY_SELECTORS})
        if not selector:
            raise ValueError(f"Selector missing or ambiguous: {name}; run mode=discovery")
        return selector

    async def select_today(self, page):
        before_dates = await self.selected_dates(page)
        local_today = datetime.now(ZoneInfo(self.config.site_timezone)).date()
        # Clicking Today can be a no-op when the date input already shows this
        # single day. Require new energy content when the date range changes.
        changed = before_dates != (local_today, local_today)
        if changed:
            await self.begin_transition(page)
        with dashboard_wait('today_button'):
            await (await unique(page, 'today')).click()
        chart = await unique(page, 'chart')
        energy = chart.get_by_role('button', name=re.compile(r'^(Energie|Energy)$'))
        with dashboard_wait('energy_tab'):
            await energy.click()
        await self.wait_energy(page, changed=changed)
        dates = await self.selected_dates(page)
        if dates[0] != dates[1]:
            raise ValueError("Today did not select a single calendar day")
        return dates[0]

    async def selected_dates(self, page):
        raw = await (await unique(page, 'date_input')).input_value()
        tokens = re.findall(r'\d{2}\.\d{2}\.\d{4}', raw)
        if len(tokens) != 2:
            raise ValueError("Unrecognized UI date format; run discovery")
        return tuple(datetime.strptime(t, '%d.%m.%Y').date() for t in tokens)

    async def previous_day(self, page, expected: date):
        await self.begin_transition(page)
        with dashboard_wait('previous_button'):
            await (await unique(page, 'previous')).click()
        with dashboard_wait('historical_date'):
            await page.wait_for_function("""expected => document.querySelector('[data-testid="dashboard-date-range-input"]')?.value === expected""", arg=f'{expected:%d.%m.%Y} – {expected:%d.%m.%Y}')
        await self.wait_energy(page, changed=True)
        if await self.selected_dates(page) != (expected, expected):
            raise ValueError("Historical period did not match requested day")

    async def day_energy(self, page, expected: date) -> DayEnergy:
        try:
            return await self._day_energy(page, expected)
        except ParseError as error:
            viewport = page.viewport_size
            if (error.reason not in {'distribution_energy_incomplete', 'distribution_labels_missing'}
                    or error.field not in {'production_card', 'consumption_card'}
                    or error.unrecognized_tooltip_count != 0
                    or not viewport or viewport['width'] >= 1920):
                raise
            # Responsive bars can omit percent text in small slices. Re-render
            # the same date once, then read real tooltips with all checks intact.
            LOGGER.warning('Energy distribution labels incomplete in %s; widening browser to 1920 px for one tooltip retry', error.field)
            await page.mouse.move(0, 0)
            with dashboard_wait('tooltip_dismiss'):
                await page.locator('[role=tooltip]').filter(visible=True).first.wait_for(state='hidden', timeout=5000)
            await page.set_viewport_size({**viewport, 'width': 1920})
            await page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
            await self.wait_energy(page)
            return await self._day_energy(page, expected)

    async def _day_energy(self, page, expected: date) -> DayEnergy:
        if await self.selected_dates(page) != (expected, expected):
            raise ValueError("Refusing overlapping or wrong energy period")
        quantities = {}
        production_selector = await self.energy_card_selector(page, 'production_card')
        consumption_selector = await self.energy_card_selector(page, 'consumption_card')
        production = page.locator(production_selector)
        consumption = page.locator(consumption_selector)
        quantities['pv_energy'] = ValueParser.parse(await production.inner_text(), 'kWh', field='production_card')
        quantities['consumption_energy'] = ValueParser.parse(await consumption.inner_text(), 'kWh', field='consumption_card')
        kpi = ValueParser.parse(await (await unique(page, 'kpis')).inner_text(), 'kWh', field='production_kpi')
        if abs(kpi.value - quantities['pv_energy'].value) > max(kpi.resolution, quantities['pv_energy'].resolution):
            raise ValueError("Energy cards and production KPI disagree; page still loading")
        # Zero totals can establish a component even when its percentage label
        # is omitted. A rounded 100% label alone never proves a zero component.
        if quantities['pv_energy'].value == 0:
            quantities['grid_export_energy'] = quantities['pv_energy']
            quantities['self_consumption_energy'] = quantities['pv_energy']
        if quantities['consumption_energy'].value == 0:
            quantities['grid_import_energy'] = quantities['consumption_energy']
            quantities['self_consumption_energy'] = quantities['consumption_energy']
        for card, selector, card_name, allowed in (
                (production, production_selector, 'production_card', {'grid_export_energy', 'self_consumption_energy'}),
                (consumption, consumption_selector, 'consumption_card', {'grid_import_energy', 'self_consumption_energy'})):
            total = quantities['pv_energy' if card is production else 'consumption_energy']
            if total.value == 0:
                # A displayed zero total of nonnegative components proves zero.
                for key in allowed:
                    quantities.setdefault(key, total)
                continue
            labels = card.get_by_text(re.compile(r'^\d+(?:[.,]\d+)?\s*%$')).filter(visible=True)
            label_count = await labels.count()
            if label_count == 0:
                # Totals can render before their distribution. Briefly wait for
                # either actual labels or a unique rendered pair, then retry the
                # locator. An empty label list must still reach bar extraction.
                try:
                    await page.wait_for_function(r"""selector => {
                      const scope = document.querySelector(selector);
                      if (!scope) return false;
                      const labels = Array.from(scope.querySelectorAll('*')).some(el =>
                        el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden' &&
                        /^\d+(?:[.,]\d+)?\s*%$/.test(el.innerText?.trim() || ''));
                      return labels || (BAR_POSITIONS)(scope).positions.length > 0;
                    }""".replace('BAR_POSITIONS', BAR_POSITIONS),
                        arg=selector, timeout=1500)
                except PlaywrightTimeoutError:
                    pass
                label_count = await labels.count()
            parts = {}
            unrecognized_tooltip_count = 0
            visible_tooltip = page.locator('[role=tooltip]').filter(visible=True).first
            for label in await labels.all():
                # Dismiss the previous tooltip even when both portions say 50%.
                await page.mouse.move(0, 0)
                with dashboard_wait('tooltip_dismiss'):
                    await visible_tooltip.wait_for(state='hidden', timeout=5000)
                percent = ' '.join((await label.inner_text()).split())
                with dashboard_wait('tooltip_hover'):
                    await label.hover()
                with dashboard_wait('percentage_tooltip'):
                    text = await self.read_energy_tooltip(page, card_name, percent=percent)
                key = self.energy_key(text, allowed)
                if key:
                    parts[key] = ValueParser.parse(text, 'kWh', field=key)
                else:
                    unrecognized_tooltip_count += 1
            # Self-use is the same energy in both cards. Reuse the explicit
            # production quantity, including its resolution, if the second
            # label is absent. Unknown tooltips remain errors. Require an import
            # and a matching consumption total; never derive it from percent.
            labelled_fields = set(parts)
            for key in allowed - parts.keys():
                if key == 'self_consumption_energy' and key in quantities and not unrecognized_tooltip_count:
                    parts[key] = quantities[key]
            bar_candidate_count, bar_fields = None, []
            if not allowed <= parts.keys() and not unrecognized_tooltip_count:
                bar_parts, bar_candidate_count, bar_unknown, bar_fields = await self.bar_energy(
                    page, card, card_name, allowed, total)
                for key in labelled_fields & bar_parts.keys():
                    if parts[key].value != bar_parts[key].value:
                        raise ParseError('Percentage and bar tooltip readings conflict', field=card_name)
                parts.update(bar_parts)
                unrecognized_tooltip_count += bar_unknown
                if bar_parts:
                    LOGGER.info('Energy distribution recovered from bar tooltips in %s: %s', card_name, ', '.join(sorted(bar_parts)))
            if not allowed <= parts.keys():
                message = "Distribution labels missing; no zero assumed" if label_count == 0 else "Distribution energy incomplete; run discovery"
                raise ParseError(message, field=card_name,
                                 missing_fields=allowed - parts.keys(), label_count=label_count,
                                 unrecognized_tooltip_count=unrecognized_tooltip_count,
                                 bar_hover_candidate_count=bar_candidate_count, bar_tooltip_fields=bar_fields)
            difference = abs(sum(q.value for q in parts.values()) - total.value)
            tolerance = total.resolution + sum(q.resolution for q in parts.values())
            if difference > tolerance:
                raise ParseError("Distribution does not match displayed total", field=card_name)
            for key, quantity in parts.items():
                if key in quantities and abs(quantities[key].value - quantity.value) > max(quantities[key].resolution, quantity.resolution):
                    raise ParseError("Production and consumption self-use disagree", field=key)
                quantities[key] = quantity
        await page.mouse.move(0, 0)
        if await self.selected_dates(page) != (expected, expected):
            raise ValueError("Date changed during scrape")
        return DayEnergy(expected, {k:q.value for k,q in quantities.items()}, {k:q.resolution for k,q in quantities.items()})

    async def live(self, page) -> ScrapeResult:
        result = ScrapeResult(values={'scraped_at': datetime.now(timezone.utc).isoformat()})
        for key, scope, unit in (('outside_temperature', 'temperature', '°C'), ('pv_power', 'pv_power', 'W')):
            try:
                target = await unique(page, scope)
                text = await target.inner_text()
                if key == 'pv_power':
                    nominal = target.locator('[data-testid="current-power.nomalized-max-power"]')
                    if await nominal.count() == 1:
                        text = text.replace(await nominal.inner_text(), '')
                result.values[key] = float(ValueParser.parse(text, unit).value)
            except Exception:
                result.warnings.append(key)
        try:
            status = (await (await unique(page, 'site_status')).inner_text()).strip().lower()
            result.values['site_status'] = status
        except Exception:
            result.warnings.append('site_status')
        try:
            label = page.get_by_text(re.compile(r'^(Aktualisiert:|Updated:)$'))
            if await label.count() == 1:
                text = await label.evaluate('el => el.parentElement.innerText')
                result.values['last_update'] = text.split(':', 1)[-1].strip()[:100]
        except Exception:
            result.warnings.append('last_update')
        try:
            flow = await unique(page, 'flow')
            text = await flow.evaluate("""el => Array.from(el.querySelectorAll('svg text'))
                .filter(x => x.getClientRects().length && getComputedStyle(x).visibility !== 'hidden')
                .map(x => x.textContent).join(' ')""")
            for key, words in (('consumption_power', KEYWORDS['consumption']),):
                pattern = '|'.join(re.escape(w) for w in sorted(words, key=len, reverse=True))
                match = re.search(r'(?:' + pattern + r')\s*([-+]?\d[\d.,\s]*\s*(?:kW|MW|W))', text, re.I)
                if match:
                    result.values[key] = float(ValueParser.parse(match.group(1), 'W').value)
            result.values.update(self.grid_power(text))
        except Exception:
            result.warnings.append('power_flow')
        return result
