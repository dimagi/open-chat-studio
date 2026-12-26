const radioTab = 'label[data-radio-tab] > input[type="radio"]';

// daisyUI also shows panels for [aria-selected=true]. Only set it when we can keep it in sync.
function syncTabs(root) {
  for (const input of root.querySelectorAll(radioTab)) {
    input.parentElement.setAttribute('aria-selected', String(input.checked));
  }
}

document.addEventListener('DOMContentLoaded', () => syncTabs(document));
document.addEventListener('htmx:load', (event) => syncTabs(event.target));

// Only the newly checked radio fires change, so refresh the other tabs too.
document.addEventListener('change', (event) => {
  const radio = event.target;
  if (!(radio instanceof HTMLInputElement) || !radio.matches(radioTab)) return;

  const list = radio.closest('[role="tablist"]');
  if (list) syncTabs(list);
});
