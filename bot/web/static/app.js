// Small helpers; every page also works without them.
document.addEventListener('submit', e => {
  const f = e.target;
  if (f.dataset.ask && !confirm(f.dataset.ask)) { e.preventDefault(); return; }
  if (f.method === 'post') setTimeout(() => f.querySelectorAll('button').forEach(b => b.disabled = true));
});
addEventListener('pageshow', () => document.querySelectorAll('form button:disabled').forEach(b => b.disabled = false));
document.querySelectorAll('[data-submit]').forEach(s => s.addEventListener('change', () => s.form.submit()));

// "New investor…" opens the name field
document.querySelectorAll('select[data-new]').forEach(s => {
  const row = s.form.querySelector(`[data-for="${s.dataset.new}"]`), input = row.querySelector('input');
  const sync = () => { row.hidden = s.value !== 'new'; input.required = !row.hidden; };
  s.addEventListener('change', sync); sync();
});

// Choosing a car fills in its usual rent
const amount = document.querySelector('input[data-rents]');
if (amount) {
  const f = amount.form, rents = {};
  amount.dataset.rents.trim().split(/\s+/).forEach(x => { const [id, sum, cur] = x.split(':'); rents[id] = [sum, cur]; });
  let filled = '';
  const fill = () => {
    const r = rents[f.car.value];
    if (f.querySelector('[name=id]')) return;               // correcting an existing payment
    if (amount.value && amount.value !== filled) return;  // typed by hand
    amount.value = filled = r && r[0] !== '0' ? r[0] : '';
    if (r) f.currency.value = r[1];
  };
  f.car.addEventListener('change', fill); fill();
}
