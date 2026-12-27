/* A 统计按学校给出的等级计数。4.0 由后台换算，两者不互推。 */
const GradeView = (() => {
  const labels = {letters: 'A 统计', gpa: '4.0 制换算'};
  const webKey = 'mb.gradeMode';
  const valid = mode => mode === 'letters' || mode === 'gpa';
  const byId = id => document.getElementById(id);
  const note = byId('gradeModeNote').textContent;
  const dialog = byId('gradeModeDialog');
  const form = byId('gradeModeForm');
  let mode = 'letters';
  let changed;
  let saving = false;

  function apply(next) {
    if (!valid(next)) return;
    const different = mode !== next;
    mode = next;
    byId('gradeModeStatus').textContent = labels[mode];
    byId('gradeTabLabel').textContent = mode === 'letters' ? labels.letters : 'GPA';
    if (different) changed();
  }

  function open() {
    if (dialog.open) return;
    form.elements.gradeMode.value = mode;
    byId('gradeModeError').hidden = true;
    dialog.showModal();
    form.querySelector('input:checked').focus({preventScroll: true});
    dialog.scrollTop = 0;
  }

  async function restore(status) {
    // 桌面版以本机保存的设置为准。网页预览没有桌面配置。
    if (!('grade_mode' in status) && !status.need_setup) {
      try { apply(localStorage.getItem(webKey)); } catch (_) {}
      return;
    }
    if (valid(status.grade_mode)) {
      apply(status.grade_mode);
      return;
    }
    // 先完成选择，再进入登录或使用教程，避免多个弹窗争夺焦点。
    const closed = new Promise(resolve => dialog.addEventListener('close', resolve, {once: true}));
    open();
    await closed;
  }

  async function confirm(event) {
    event.preventDefault();
    if (saving) return;
    const next = form.elements.gradeMode.value;
    if (!valid(next)) return;
    saving = true;
    const error = byId('gradeModeError');
    error.hidden = true;
    for (const el of form.elements) el.disabled = true;
    try {
      if (window.pywebview?.api) {
        const result = await window.pywebview.api.save_grade_mode(next);
        if (!result?.ok || result.mode !== next) {
          error.textContent = result?.error || '暂时无法保存，请重试。';
          error.hidden = false;
          return;
        }
      } else {
        localStorage.setItem(webKey, next);
      }
    } catch (_) {
      error.textContent = '未能保存选择，请稍后重试。';
      error.hidden = false;
      return;
    } finally {
      saving = false;
      for (const el of form.elements) el.disabled = false;
      if (!error.hidden) byId('gradeModeConfirm').focus();
    }
    dialog.close();
    apply(next);
  }

  function bind(onChange) {
    changed = onChange;
    form.addEventListener('submit', confirm);
    dialog.addEventListener('cancel', event => { if (saving) event.preventDefault(); });
    dialog.addEventListener('keydown', event => event.stopPropagation());
    byId('gradeModeCancel').addEventListener('click', () => dialog.close());
    document.addEventListener('click', event => {
      if (event.target.closest('[data-grade-choice]')) open();
    });
  }

  function letter(raw) {
    const key = String(raw ?? '').trim().toUpperCase();
    return /^[A-F][+*-]?$/.test(key) ? key : '';
  }

  function group(raw) {
    const mark = letter(raw);
    if (!mark) return 'missing';
    return ['A', 'B', 'C', 'D'].includes(mark) ? mark : 'other';
  }

  function distribution(levels) {
    const counts = {A: 0, B: 0, C: 0, D: 0, other: 0, missing: 0};
    for (const level of levels) counts[group(level)]++;
    return {counts, total: levels.length, rated: levels.length - counts.missing, a: counts.A};
  }

  function taskGrades(tasks) {
    // 任务列表在每门课程内已经合并去重，不能再把首页的扁平列表加一遍。
    let a = 0, rated = 0;
    for (const task of tasks || []) {
      if (!task.graded || task.grade_unpublished) continue;
      const mark = letter(task.level);
      if (!mark) continue;
      if (mark === 'A') a++;
      rated++;
    }
    return {a, rated};
  }

  function ratio(n, d) {
    return d ? (100 * n / d).toFixed(1).replace(/\.0$/, '') + '%' : '—';
  }

  function overview(data) {
    const courses = data?.courses || [];
    const s = data?.summary || {};
    const stats = distribution(courses.map(c => c.overall_level));
    const pct = courses.filter(c => group(c.overall_level) === 'A' && Number.isFinite(c.overall_percent));
    stats.percentCount = pct.length;
    stats.aMean = pct.length ? pct.reduce((sum,c) => sum + c.overall_percent, 0) / pct.length : null;
    const hasLetters = stats.rated > 0;
    const hasGpa = Number.isFinite(s.gpa_estimated);
    const noLetters = stats.total ? '暂未读到课程字母总评' : '暂无课程';
    const aText = hasLetters ? `${stats.a} / ${stats.total} 门课获 A，占全部课程 ${ratio(stats.a, stats.total)}` : noLetters;
    const cell = mode === 'letters'
      ? {n: hasLetters ? `${stats.a}/${stats.total}` : '—', l: hasLetters ? `A 科目 · ${ratio(stats.a, stats.total)}` : 'A 科目',
         c: hasLetters ? 'var(--green)' : 'var(--dim)', title: aText}
      : {n: hasGpa ? s.gpa_estimated.toFixed(2) : '—', l: 'GPA（参考）',
         c: hasGpa ? 'var(--blue)' : 'var(--dim)', title: note};
    const badge = mode === 'letters' ? (hasLetters ? stats.a : '—') : (s.gpa_estimated_count || '—');
    const title = mode === 'letters' ? aText : `${s.gpa_estimated_count || 0} 门课程参与换算`;
    return {stats, cell, badge, title};
  }

  function filters(stats, current) {
    const items = [
      ['all', '全部', stats.total], ['A', 'A', stats.a],
      ['B', 'B', stats.counts.B], ['C', 'C', stats.counts.C], ['D', 'D', stats.counts.D],
      ['other', '其他等级', stats.counts.other], ['missing', '未出等级', stats.counts.missing]
    ];
    return `<div class="grade-filters" role="group" aria-label="按课程总评筛选">
      ${items.filter(([k, , n]) => n || !['missing', 'other'].includes(k))
        .map(([k, text, n]) => `<button type="button" data-grade-filter="${k}"
          aria-pressed="${current === k}" ${n ? '' : 'disabled'}>
          ${k === 'all' ? '' : `<i class="grade-band-${k}"></i>`}${text}<b>${n}</b></button>`).join('')}
    </div>`;
  }

  function metric(name, a, rated, unit) {
    return `<div class="grade-metric">
      <span>${name}</span><strong>${ratio(a, rated)}</strong>
      <small>${rated ? `${a} / ${rated} ${unit}` : '暂无字母等级'}</small>
    </div>`;
  }

  function letterHero(stats, taskCounts) {
    const {a, rated, total, counts} = stats;
    const show = rated > 0;
    // 等级齐全时两个比例完全相同，改为显示 A 科目的实际均分。
    const second = counts.missing ? metric('已出等级中 A 占比', a, rated, '门')
      : stats.aMean != null ? `<div class="grade-metric">
        <span>A 科目平均分</span><strong>${stats.aMean.toFixed(1)}%</strong>
        <small>按 ${stats.percentCount} 门有分数的课计算</small></div>`
      : `<div class="grade-metric"><span>其他等级</span><strong>${total-a} 门</strong>
        <small>${a === total ? '全部课程获 A' : '已出全部等级'}</small></div>`;
    const progress = Object.entries(counts).filter(([, n]) => n).map(([k, n]) =>
      `<i class="grade-band-${k}" style="flex:${n}"></i>`).join('');
    return `<div class="grade-a-grid">
      <div class="grade-lead">
        <div class="grade-number"><strong>${show ? a : '—'}</strong><span>/ ${total} 门</span></div>
        <div class="grade-share">占全部课程 <b>${show ? ratio(a, total) : '—'}</b></div>
      </div>
      <div class="grade-secondary">
        ${second}
        ${metric('作业获 A 比例', taskCounts.a, taskCounts.rated, '项')}
      </div>
    </div>
    <div class="grade-band" aria-hidden="true">${progress}</div>
    <div class="grade-caption">${show
      ? '科目看学校总评。作业只统计有字母等级的任务。'
      : '暂未读到课程字母总评，百分数和作业成绩不会代替总评。'}</div>`;
  }

  function gpaHero(s, total) {
    const n = Number.isFinite(s.gpa_estimated) ? s.gpa_estimated_count || 0 : 0;
    const off = s.gpa_official;
    const official = Number.isFinite(off?.value) && Number.isFinite(off?.scale);
    const metric = (name, text) => `<div class="grade-metric"><span>${name}</span><strong>${text}</strong></div>`;
    return `<div class="grade-a-grid">
      <div class="grade-lead">
        <div class="grade-number"><strong>${n ? s.gpa_estimated.toFixed(2) : '—'}</strong><span>/ 4.00</span></div>
        <div class="grade-share">${n ? `${n} / ${total} 门课参与换算` : '暂无可换算的课程总评'}</div>
      </div>
      <div class="grade-secondary">
        ${metric('总评平均分', s.mean_percent != null ? s.mean_percent.toFixed(1) + '%' : '—')}
        ${metric('未参与换算', (total - n) + ' 门')}
      </div>
    </div>
    <div class="grade-caption grade-warning">${note}</div>
    ${official ? `<div class="grade-caption">学校页面另列 GPA · ${off.value} / ${off.scale}</div>` : ''}`;
  }

  function digest(d) {
    if (mode !== 'letters') return null;
    // 旧晚报只有百分制均分和估算 GPA，不能据此还原往日的 A 数。
    if (!Array.isArray(d.course_levels)) {
      return '<div class="grade-legacy">这期晚报未记录课程字母等级，无法统计当时的 A 科目数。</div>';
    }
    const {a, total, rated} = distribution(d.course_levels);
    return `<div class="dg-hero grade-digest">
      <div><div class="gv">${rated ? `${a}/${total}` : '—'}</div><div class="gl">A 科目 / 全部</div></div>
      <div class="gs">${rated
        ? `占全部课程 <b>${ratio(a, total)}</b>${rated < total ? `<br>已出等级的 ${rated} 门课中占 ${ratio(a, rated)}` : ''}`
        : '这期暂无课程字母等级'}${d.partial ? '<br>部分课程沿用缓存' : ''}</div>
    </div>`;
  }

  return {bind, restore, group, overview, taskGrades, ratio, filters, letterHero, gpaHero, digest,
          get letters() { return mode === 'letters'; }};
})();
