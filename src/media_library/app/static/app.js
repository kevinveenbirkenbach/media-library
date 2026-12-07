const ICONS = { images: '🖼️', videos: '🎞️', audio: '🎵', models: '🧊', textures: '🧱' };
const $ = (selector) => document.querySelector(selector);
let role = 'viewer';

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === 'class') node.className = value;
    else node.setAttribute(key, value);
  }
  node.append(...children.filter((child) => child !== null && child !== undefined));
  return node;
}

async function api(path, options = {}) {
  const response = await fetch(path, options);
  if (!response.ok) throw new Error(`${response.status}: ${await response.text()}`);
  return response.json();
}

function fileUrl(row, item) {
  const params = new URLSearchParams({ collection_path: row.path, item: item.path });
  return `/api/file/${encodeURIComponent(row.store)}?${params}`;
}

function firstOf(row, prefix) {
  return row.items.find((item) => item.media_type.startsWith(prefix));
}

function media(row, item, controls) {
  const url = fileUrl(row, item);
  if (item.media_type.startsWith('image/')) {
    return el('img', controls ? { src: url, alt: row.title } : { src: url, alt: row.title, loading: 'lazy', class: 'thumb' });
  }
  if (item.media_type.startsWith('video/')) {
    return el('video', controls ? { src: url, controls: '' } : { src: url, muted: '', preload: 'metadata', class: 'thumb' });
  }
  if (item.media_type.startsWith('audio/')) return el('audio', { src: url, controls: '' });
  return null;
}

function thumbnail(row) {
  const item = firstOf(row, 'image/') || firstOf(row, 'video/');
  return item ? media(row, item, false) : el('div', { class: 'thumb', 'aria-hidden': 'true' }, ICONS[row.kind] || '📁');
}

function card(row) {
  const tags = el('span', { class: 'tags' }, ...(row.tags || []).map((tag) => el('span', { class: 'tag' }, tag)));
  const button = el('button', { class: 'card', type: 'button' }, thumbnail(row),
    el('span', { class: 'text' }, el('strong', {}, row.title),
      el('small', {}, `${row.date} · ${row.items.length} ${row.items.length === 1 ? 'file' : 'files'}`),
      el('small', { class: 'rights', title: row.rights }, row.rights), tags));
  button.addEventListener('click', () => open(row));
  return el('li', {}, button);
}

function open(row) {
  $('#detail-title').textContent = row.title;
  $('#detail-meta').textContent = `${row.store}: ${row.path} · ${(row.creator || []).join(', ')} · ${row.rights}`;
  const shown = firstOf(row, 'video/') || firstOf(row, 'image/') || firstOf(row, 'audio/');
  $('#detail-preview').replaceChildren(...(shown ? [media(row, shown, true)] : []));
  $('#detail-items').replaceChildren(...row.items.map((item) =>
    el('li', {}, el('a', { href: fileUrl(row, item), target: '_blank', rel: 'noopener' }, item.path))));
  const form = $('#edit');
  form.hidden = role === 'viewer';
  form.dataset.source = row.store;
  form.dataset.path = row.path;
  for (const name of ['title', 'date', 'rights', 'description']) form.elements[name].value = row[name] || '';
  for (const name of ['creator', 'subject', 'tags']) form.elements[name].value = (row[name] || []).join(', ');
  $('#edit-status').textContent = '';
  $('#detail').showModal();
}

const list = (value) => value.split(',').map((part) => part.trim()).filter(Boolean);

async function save(event) {
  event.preventDefault();
  const form = event.target;
  const body = {
    title: form.elements.title.value, date: form.elements.date.value, rights: form.elements.rights.value,
    description: form.elements.description.value, creator: list(form.elements.creator.value),
    subject: list(form.elements.subject.value), tags: list(form.elements.tags.value),
  };
  const params = new URLSearchParams({ collection_path: form.dataset.path });
  try {
    await api(`/api/collection/${encodeURIComponent(form.dataset.source)}?${params}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    $('#edit-status').textContent = 'Saved';
    await search();
  } catch (error) {
    $('#edit-status').textContent = error.message;
  }
}

async function search() {
  const params = new URLSearchParams(new FormData($('#search')));
  const rows = await api(`/api/search?${params}`);
  $('#count').textContent = `${rows.length} ${rows.length === 1 ? 'collection' : 'collections'}`;
  $('#results').replaceChildren(...rows.map(card));
}

async function start() {
  role = (await api('/api/me')).role;
  $('#role').textContent = role;
  const facets = await api('/api/facets');
  for (const [name, values] of Object.entries(facets)) {
    $(`#search [name=${name}]`).append(...values.map((value) => el('option', { value }, value)));
  }
  let timer;
  $('#search').addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(search, 200); });
  $('#search').addEventListener('submit', (event) => { event.preventDefault(); search(); });
  $('#edit').addEventListener('submit', save);
  await search();
}

start();
