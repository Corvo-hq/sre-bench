(() => {
  const root = document.documentElement;
  const themeButton = document.querySelector('.theme-toggle');
  const systemTheme = matchMedia('(prefers-color-scheme: dark)');
  const storageKey = 'sre-bench-theme';
  try {
    const saved = localStorage.getItem(storageKey);
    if (saved === 'dark' || saved === 'light') root.dataset.theme = saved;
  } catch {
    // Browser storage can be unavailable in private or restricted sessions.
  }

  function darkTheme() {
    return root.dataset.theme ? root.dataset.theme === 'dark' : systemTheme.matches;
  }

  function updateThemeButton() {
    const dark = darkTheme();
    themeButton.textContent = dark ? '淺色' : '深色';
    themeButton.setAttribute('aria-label', dark ? '切換淺色模式' : '切換深色模式');
    themeButton.setAttribute('aria-pressed', String(dark));
  }

  themeButton.hidden = false;
  updateThemeButton();
  themeButton.addEventListener('click', () => {
    root.dataset.theme = darkTheme() ? 'light' : 'dark';
    try {
      localStorage.setItem(storageKey, root.dataset.theme);
    } catch {
      // The theme remains available for the current page.
    }
    updateThemeButton();
    drawTimeline();
  });
  systemTheme.addEventListener('change', () => {
    updateThemeButton();
    drawTimeline();
  });

  const chart = document.querySelector('#timeline-chart');
  const points = [...document.querySelectorAll('#timeline-points li')].map(point => Date.parse(point.dataset.stamp));
  const chartContext = chart?.getContext('2d');
  const timeLabel = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Asia/Taipei', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  });
  const dayLabel = new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Taipei', year: 'numeric', month: '2-digit', day: '2-digit',
  });
  const shortDayLabel = new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Taipei', month: '2-digit', day: '2-digit',
  });

  function drawTimeline() {
    if (!chartContext || !points.length) return;
    const style = getComputedStyle(root);
    const { width, height } = chart.getBoundingClientRect();
    if (width === 0) return;
    const ratio = devicePixelRatio || 1;
    chart.width = Math.round(width * ratio);
    chart.height = Math.round(height * ratio);
    const ctx = chartContext;
    ctx.scale(ratio, ratio);
    const left = 28;
    const right = width - 22;
    const top = 10;
    const bottom = height - 25;
    const last = points.at(-1);
    const crossesMidnight = dayLabel.format(points[0]) !== dayLabel.format(last);
    const tickLabel = stamp => crossesMidnight
      ? `${shortDayLabel.format(stamp)} ${timeLabel.format(stamp)}` : timeLabel.format(stamp);
    const duration = Math.max(last - points[0], 3_600_000);
    const start = points[0] - duration * .07;
    const end = last + duration * .03;
    const x = stamp => left + (stamp - start) * (right - left) / (end - start);
    const y = count => bottom - count * (bottom - top) / points.length;
    ctx.font = '12px monospace';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    ctx.fillStyle = style.getPropertyValue('--muted');
    ctx.strokeStyle = style.getPropertyValue('--border');
    const ticks = new Set([0, Math.floor(points.length / 2), points.length]);
    for (const count of ticks) {
      ctx.fillText(String(count), left - 6, y(count));
      ctx.beginPath();
      ctx.moveTo(left, y(count));
      ctx.lineTo(right, y(count));
      ctx.stroke();
    }
    ctx.textBaseline = 'top';
    ctx.textAlign = 'left';
    ctx.fillText(tickLabel(points[0]), left, bottom + 8);
    ctx.textAlign = 'right';
    if (points.length > 1) ctx.fillText(tickLabel(last), right, bottom + 8);
    const trace = () => {
      ctx.beginPath();
      ctx.moveTo(left, y(0));
      points.forEach((stamp, index) => {
        ctx.lineTo(x(stamp), y(index));
        ctx.lineTo(x(stamp), y(index + 1));
      });
      ctx.lineTo(right, y(points.length));
    };
    trace();
    ctx.lineTo(right, bottom);
    ctx.closePath();
    ctx.fillStyle = style.getPropertyValue('--success');
    ctx.fill();
    trace();
    ctx.strokeStyle = style.getPropertyValue('--green');
    ctx.lineWidth = 2;
    ctx.stroke();
  }

  if (chartContext && points.length) {
    chart.hidden = false;
    document.querySelector('.timeline-details').open = false;
    new ResizeObserver(drawTimeline).observe(chart);
    drawTimeline();
  }

  const catalog = document.querySelector('#catalog');
  if (!catalog) return;

  const query = document.querySelector('#search');
  const category = document.querySelector('#category');
  const scope = document.querySelector('#scope');
  const count = document.querySelector('#filter-count');
  const notice = document.querySelector('#catalog-notice');
  const cards = document.querySelector('#cards');
  const formalCards = document.querySelector('#formal-cards');
  const pagination = document.querySelector('#formal-pages');
  const previous = document.querySelector('#previous');
  const next = document.querySelector('#next');
  const pageLabel = document.querySelector('#page-label');
  const normalize = value => value.normalize('NFKC').toLowerCase();
  const listing = [...cards.children].map(card => ({
    card, haystack: normalize(`${card.textContent} ${card.dataset.signals}`),
  }));
  const pageSize = 12;
  const healthy = category.querySelector('option[value="healthy"]');
  let formalData;
  let formalRequest;
  let page = 0;

  function element(tag, className, value) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (value) node.textContent = value;
    return node;
  }

  function formalCard(item) {
    const { candidate, mechanism, categoryKey, difficulty, config } = item;
    const card = element('article', 'case-card');
    const top = element('div', 'case-top');
    top.append(element('span', 'case-id', candidate.fault_id || 'CONTROL'),
      element('span', '', formalData.categories[categoryKey]),
      element('span', 'case-status', difficulty));
    const description = element('dl', 'case-description');
    const conditions = element('div');
    conditions.append(element('dt', '', '測試條件'), element('dd', '', config));
    description.append(conditions);
    const details = element('details', 'candidate-details');
    details.append(element('summary', '', mechanism ? '注入方式、預期訊號與案號' : '預期訊號與案號'));
    if (mechanism) details.append(element('p', '', mechanism.injection));
    details.append(element('p', '', mechanism?.signals || '服務維持健康，沒有故障訊號或服務超標。'),
      element('p', 'case-en', candidate.id));
    const status = mechanism ? '正式候選 · 待評測' : '健康對照 · 待評測';
    card.append(top, element('h3', '', mechanism?.title_zh || '健康對照'),
      description, details, element('p', 'card-unrun', status));
    return card;
  }

  async function loadFormal() {
    const response = await fetch('formal-cases.json');
    if (!response.ok) throw Error(`HTTP ${response.status}`);
    const data = await response.json();
    const labels = data.labels;
    const items = data.cases.map(candidate => {
      const mechanism = data.mechanisms[candidate.fault_id];
      const categoryKey = mechanism?.category || 'healthy';
      const difficulty = labels.difficulty[candidate.difficulty] || candidate.difficulty;
      const intensityFormat = labels.intensity_unit[mechanism?.intensity_unit] || '強度 {value}';
      const config = [
        labels.traffic[candidate.traffic] || candidate.traffic,
        labels.phase[candidate.phase] || candidate.phase,
        labels.condition[candidate.condition] || candidate.condition,
        candidate.intensity == null ? '' : intensityFormat.replace('{value}', candidate.intensity),
      ].filter(Boolean).join(' · ');
      const haystack = normalize(`${Object.values(candidate).join(' ')} ${Object.values(mechanism || {}).join(' ')} ${data.categories[categoryKey]} ${difficulty} ${config}`);
      return { candidate, mechanism, categoryKey, difficulty, config, haystack };
    });
    return { ...data, items };
  }

  function toggleFormalControls(formal) {
    const wasFormal = !formalCards.hidden;
    cards.hidden = formal;
    formalCards.hidden = !formal;
    healthy.hidden = !formal;
    if (!formal && wasFormal && category.value === 'healthy') category.value = '';
  }

  async function render() {
    const selectedScope = scope.value;
    const formal = selectedScope === 'formal';
    toggleFormalControls(formal);
    const token = normalize(query.value.trim());
    const selectedCategory = category.value;
    const matches = (entryCategory, haystack) => (!selectedCategory || entryCategory === selectedCategory) && haystack.includes(token);
    notice.hidden = true;
    pagination.hidden = true;

    if (!formal) {
      let visible = 0;
      for (const { card, haystack } of listing) {
        const scopeMatches = !selectedScope || (selectedScope === 'pilot' ? card.dataset.state !== 'planned' : card.dataset.state === 'planned');
        card.hidden = !scopeMatches || !matches(card.dataset.category, haystack);
        visible += Number(!card.hidden);
      }
      count.textContent = `顯示 ${visible} / ${listing.length} 個機制`;
      if (!visible) {
        notice.textContent = '找不到符合條件的機制。';
        notice.hidden = false;
      }
      return;
    }

    if (!formalData) {
      count.textContent = '載入題庫案例…';
      if (formalRequest) return;
      formalRequest = loadFormal();
      try {
        formalData = await formalRequest;
      } catch {
        if (scope.value === 'formal') count.textContent = '無法載入題庫案例。請切換範圍後再試。';
        return;
      } finally {
        formalRequest = undefined;
      }
      return render();
    }
    const items = formalData.items.filter(item => matches(item.categoryKey, item.haystack));
    const pages = Math.ceil(items.length / pageSize);
    page = Math.min(page, Math.max(0, pages - 1));
    const offset = page * pageSize;
    formalCards.replaceChildren(...items.slice(offset, offset + pageSize).map(formalCard));
    count.textContent = `找到 ${items.length} / ${formalData.items.length} 筆題庫案例`;
    if (items.length) {
      pagination.hidden = pages <= 1;
      previous.disabled = page === 0;
      next.disabled = page >= pages - 1;
      pageLabel.textContent = `第 ${page + 1} / ${pages} 頁`;
    } else {
      notice.textContent = '找不到符合條件的題庫案例。';
      notice.hidden = false;
    }
  }

  if (Number(catalog.dataset.formalCount) > 0) {
    scope.add(new Option('正式候選與健康對照', 'formal'));
    document.querySelector('[data-show-formal]').addEventListener('click', () => {
      scope.value = 'formal';
      query.value = '';
      category.value = '';
      page = 0;
      render();
    });
  }
  healthy.hidden = true;
  document.querySelector('#catalog-tools').hidden = false;
  count.hidden = false;
  for (const control of [query, category, scope]) {
    control.addEventListener(control === query ? 'input' : 'change', () => {
      page = 0;
      render();
    });
  }
  for (const [button, direction] of [[previous, -1], [next, 1]]) {
    button.addEventListener('click', () => {
      page += direction;
      render();
      count.scrollIntoView({ block: 'start' });
      count.focus({ preventScroll: true });
    });
  }
  render();
})();
