const $ = id => document.getElementById(id);
const escapes = {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'};
const esc = value => String(value ?? '').replace(/[&<>"']/g, character => escapes[character]);

const states = {
  queued: '처리 대기', metadata: '녹음 정보 확인', skipped: '건너뜀',
  needs_api_key: 'GPT 계정 로그인 필요', budget_paused: '예산 제한', preparing_audio: '녹음 음량 보정 및 분할',
  transcribing: '음성 전사', matching_pdf: '강의자료 찾는 중', planning_topics: '주제와 슬라이드 범위 연결',
  writing_notes: '주제별 필기 재작성',
  finalizing_notes: '최종 필기 정리', mapping_notes: '필기와 슬라이드 대조',
  annotating_pdf: 'PDF에 필기 삽입 및 검증', saving_results: '결과 저장', completed: '완료',
  error: '오류', interrupted: '처리 중단',
  matching_class: '시간표 대조', saving_transcript: '전사본 자동 저장',
  extracting_evidence: '교수님 발언 근거 정리', verifying_results: '필기 렌더링 검증',
  selecting_base: '이전 편집본과 필기 확인', repairing_pdf: 'GPT로 출력 오류 자동 복구',
};
const activeStages = new Set([
  'metadata', 'preparing_audio', 'transcribing', 'matching_pdf', 'planning_topics', 'writing_notes',
  'finalizing_notes', 'mapping_notes', 'annotating_pdf', 'saving_results',
  'matching_class', 'saving_transcript', 'extracting_evidence', 'verifying_results',
  'selecting_base', 'repairing_pdf',
]);
const retryable = new Set(['error', 'interrupted', 'needs_api_key', 'budget_paused', 'completed']);
const outputs = [['note', '필기 MD'], ['transcript', '전사본'], ['annotated', '주석 PDF'],
  ['verification', '검증 보고서'], ['manifest', '진행 기록']];
const dateFormat = new Intl.DateTimeFormat('ko-KR', {
  timeZone: 'Asia/Seoul', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});
let displayedRecords = '';
let fetching = false;
let refreshPending = false;

function progressMarkup(record) {
  if (!activeStages.has(record.state)) return '';
  const count = record.progress;
  const measured = count && count.total > 0;
  const label = states[record.state];
  const detail = measured ? `${count.done} / ${count.total} ${record.state === 'transcribing' ? '구간' : '묶음'} 완료` : '처리 중';
  return `<div class="record-progress">
    <div class="progress-head"><strong>${label}</strong><span>${esc(detail)}</span></div>
    <progress aria-label="${label}" ${measured ? `value="${Number(count.done)}" max="${Number(count.total)}"` : ''}></progress>
  </div>`;
}

function recordingMarkup(record) {
  const id = Number(record.id);
  const time = record.recorded_at && new Date(record.recorded_at);
  const date = time && !Number.isNaN(time.getTime()) ? dateFormat.format(time) : '녹음 시간 확인 대기';
  const duration = record.duration_sec ? ` · ${Math.round(record.duration_sec / 60)}분` : '';
  const status = activeStages.has(record.state) ? '진행 중' : (states[record.state] ?? record.state);
  const tone = activeStages.has(record.state) ? 'working'
    : record.state === 'completed' ? 'good' : ['error', 'interrupted'].includes(record.state) ? 'bad' : '';
  const previews = outputs.filter(([kind]) => record.outputs?.includes(kind)).map(([kind, label]) =>
    `<button type="button" data-preview="${kind}" data-id="${id}" aria-label="${label} 미리보기">${label} 보기</button>`);
  if (retryable.has(record.state)) previews.push(`<button type="button" data-retry="${id}">다시 처리</button>`);
  return `<article class="record">
    <div class="item-head">
      <div><h3>${esc(record.subject_name || '과목 분류 전')}</h3><small>${esc(date + duration)}</small></div>
      <span class="tag ${tone}">${esc(status)}</span>
    </div>
    ${progressMarkup(record)}
    ${previews.length ? `<div class="actions">${previews.join('')}</div>` : ''}
    ${record.error ? `<div class="error">${esc(record.error)}</div>` : ''}
    ${record.notice ? `<div><small class="muted">${esc(record.notice)}</small></div>` : ''}
  </article>`;
}

async function update() {
  if (fetching) {
    refreshPending = true;
    return;
  }
  fetching = true;
  try {
    const response = await fetch('/api/status', {cache: 'no-store'});
    if (!response.ok) throw new Error('상태를 불러올 수 없습니다.');
    const data = await response.json();
    const account = data.notes_backend === 'codex_account';
    $('connection').textContent = account ? 'ChatGPT 계정 연결됨' : data.has_api_key ? 'GPT API 연결됨' : 'Codex 로그인 필요';
    $('connection').className = `tag ${data.has_notes_backend ? 'good' : 'bad'}`;
    $('cost').textContent = account ? '계정 사용' : `$${data.monthly_estimated_usd.toFixed(2)}`;
    $('budget').textContent = account ? '로컬 전사 · 별도 API 키 불필요' : `알림 한도 $${data.monthly_budget_usd.toFixed(2)} / 월`;
    $('counts').textContent = `${data.records.filter(item => item.state === 'completed').length} / ${data.records.length}`;
    $('paths').innerHTML = `<div><b>녹음</b> ${esc(data.recordings_dir)} ${data.recordings_dir_exists ? '✓' : '폴더 없음'}</div>
      <div><b>강의자료</b> ${esc(data.materials_dir)} ${data.materials_dir_exists ? '✓' : '폴더 없음'}</div>`;
    const rendered = data.records.length ? data.records.map(recordingMarkup).join('')
      : '녹음이 없습니다. 연결 폴더를 확인해 주세요.';
    if (rendered !== displayedRecords) {
      $('records').innerHTML = rendered;
      displayedRecords = rendered;
    }
  } catch (error) {
    $('connection').textContent = '서버 연결 끊김';
    $('connection').className = 'tag bad';
    console.error(error);
  } finally {
    fetching = false;
    if (refreshPending) {
      refreshPending = false;
      void update();
    }
  }
}

async function post(url, button) {
  button.disabled = true;
  $('action-status').textContent = '';
  try {
    const response = await fetch(url, {method: 'POST'});
    if (!response.ok) throw new Error('요청을 처리할 수 없습니다.');
    await update();
  } catch (error) {
    $('action-status').textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

const dialog = $('preview');
const frame = $('preview-frame');
$('records').addEventListener('click', event => {
  const button = event.target.closest('button');
  if (!button) return;
  if (button.dataset.retry) {
    void post(`/api/retry/${button.dataset.retry}`, button);
    return;
  }
  const kind = button.dataset.preview;
  const output = outputs.find(([key]) => key === kind);
  if (!output) return;
  const [, label] = output;
  const id = button.dataset.id;
  $('preview-title').textContent = `${label} 미리보기`;
  $('preview-download').href = `/api/download/${id}/${kind}`;
  frame.title = `${label} 미리보기`;
  if (kind === 'annotated') frame.removeAttribute('sandbox');
  else frame.setAttribute('sandbox', '');
  frame.src = `/api/preview/${id}/${kind}`;
  dialog.showModal();
});
$('preview-close').addEventListener('click', () => dialog.close());
dialog.addEventListener('close', () => frame.removeAttribute('src'));
$('rescan').addEventListener('click', event => void post('/api/scan', event.currentTarget));

void update();
setInterval(update, 2000);
