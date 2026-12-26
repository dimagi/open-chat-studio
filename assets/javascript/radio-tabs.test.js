import {expect, it} from 'vitest';
import './radio-tabs';

it('follows the checked radio without changing nested tabs', () => {
  const list = document.createElement('div');
  list.setAttribute('role', 'tablist');
  list.innerHTML = `
    <label role="tab" data-radio-tab><input type="radio" name="outer" checked>One</label>
    <div role="tabpanel">
      <div role="tablist">
        <label role="tab" data-radio-tab><input type="radio" name="inner" checked>Nested</label>
      </div>
    </div>
    <label role="tab" data-radio-tab><input type="radio" name="outer">Two</label>`;
  document.body.append(list);
  try {
    const [first, nested, second] = list.querySelectorAll('label');
    list.dispatchEvent(new CustomEvent('htmx:load', {bubbles: true}));
    expect(first).toHaveAttribute('aria-selected', 'true');
    expect(second).toHaveAttribute('aria-selected', 'false');
    expect(nested).toHaveAttribute('aria-selected', 'true');
    second.click();
    expect(first).toHaveAttribute('aria-selected', 'false');
    expect(second).toHaveAttribute('aria-selected', 'true');
    expect(nested).toHaveAttribute('aria-selected', 'true');
    first.click();
    expect(first).toHaveAttribute('aria-selected', 'true');
    expect(second).toHaveAttribute('aria-selected', 'false');
  } finally {
    list.remove();
  }
});
