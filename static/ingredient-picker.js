// Ingredient search on batch pages: type to find a logged purchase, or log a new one
// without leaving the page. Every ingredient is a real purchase (its id goes in a hidden
// box), and only stock that was in date on the bake day is offered. The server checks again.
(function () {
  var dataBox = document.getElementById('picker-data');
  if (!dataBox) return;
  var data = JSON.parse(dataBox.textContent);
  var byId = {};
  data.usable.forEach(function (p) { byId[p.id] = p; });

  function words(text) { return text.toLowerCase().split(/\s+/).filter(Boolean); }
  function matches(p, ws) {
    var haystack = [p.product, p.brand, p.ref, p.lot, p.supplier || ''].join(' ').toLowerCase();
    return ws.every(function (w) { return haystack.indexOf(w) !== -1; });
  }
  function details(p) {
    return [p.ref, p.brand, p.date_text, p.lot ? 'lot ' + p.lot : '', p.remaining_text + ' left']
      .filter(Boolean).join(' · ');
  }
  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  }

  // ---- One search row ----
  function setup(row) {
    var search = row.querySelector('.picker-search');
    var hidden = row.querySelector('.picker-id');
    var results = row.querySelector('.picker-results');
    var chosen = row.querySelector('.picker-chosen');
    var unit = row.querySelector('.picker-unit');
    var amount = row.querySelector('[name="extra_amount"]');

    function choose(p) {
      hidden.value = p.id;
      search.value = p.product + ' · ' + p.ref;
      chosen.textContent = details(p);
      chosen.hidden = false;
      unit.textContent = p.unit;
      results.hidden = true;
      row.classList.remove('picker-problem');
    }
    function clear() {
      hidden.value = '';
      chosen.hidden = true;
      unit.textContent = '';
    }
    function show() {
      var typed = search.value.trim();
      var ws = words(typed);
      results.innerHTML = '';
      var found = data.usable.filter(function (p) { return matches(p, ws); }).slice(0, 8);
      found.forEach(function (p) {
        var option = el('button', 'picker-option');
        option.type = 'button';
        option.appendChild(el('strong', '', p.product));
        option.appendChild(el('small', '', details(p)));
        option.addEventListener('click', function () { choose(p); amount.focus(); });
        results.appendChild(option);
      });
      if (!found.length) {
        var empty = el('div', 'picker-empty');
        if (!ws.length) {
          empty.appendChild(el('p', '', 'No ingredients logged that were in date on ' + data.baked_text + '.'));
        } else {
          empty.appendChild(el('p', '', 'No “' + typed + '” logged, or it’s out of date or used up.'));
          var blocked = data.others.filter(function (p) { return matches(p, ws); }).slice(0, 5);
          blocked.forEach(function (p) {
            empty.appendChild(el('small', '', p.ref + ' ' + p.product + ': ' + p.reason));
          });
        }
        results.appendChild(empty);
      }
      var log = el('button', 'picker-option picker-log', '+ Log new purchase' + (typed && !found.length ? ' of “' + typed + '”' : ''));
      log.type = 'button';
      log.addEventListener('click', function () { openQuick(row, found.length ? '' : typed, '', amount.value); });
      results.appendChild(log);
      results.hidden = false;
    }

    search.addEventListener('input', function () { clear(); show(); });
    search.addEventListener('focus', show);
    document.addEventListener('click', function (e) { if (!row.contains(e.target)) results.hidden = true; });
    search.addEventListener('keydown', function (e) { if (e.key === 'Escape') results.hidden = true; });
    row.pickerChoose = choose;
    row.pickerAmount = amount;
    if (hidden.value && byId[hidden.value]) choose(byId[hidden.value]);
  }

  var rowsBox = document.getElementById('picker-rows');
  var template = document.getElementById('picker-row-template');
  function addRow() {
    var row = template.content.firstElementChild.cloneNode(true);
    rowsBox.appendChild(row);
    setup(row);
    return row;
  }
  function emptyRow() {
    var rows = rowsBox.querySelectorAll('.picker-row');
    for (var i = 0; i < rows.length; i++) {
      if (!rows[i].querySelector('.picker-id').value && !rows[i].querySelector('.picker-search').value.trim()) return rows[i];
    }
    return addRow();
  }
  rowsBox.querySelectorAll('.picker-row').forEach(setup);
  var addButton = document.getElementById('add-row');
  if (addButton) addButton.addEventListener('click', function () { addRow().querySelector('.picker-search').focus(); });

  // Don't send an amount without a purchase picked: say which row needs fixing.
  var mainForm = rowsBox.closest('form');
  mainForm.addEventListener('submit', function (e) {
    var bad = null;
    rowsBox.querySelectorAll('.picker-row').forEach(function (row) {
      var problem = row.pickerAmount.value.trim() && !row.querySelector('.picker-id').value;
      row.classList.toggle('picker-problem', !!problem);
      if (problem && !bad) bad = row;
    });
    if (bad) {
      e.preventDefault();
      bad.scrollIntoView({ block: 'center' });
      bad.querySelector('.picker-search').focus();
    }
  });

  // ---- Quick "Log new purchase" form ----
  var dialog = document.getElementById('quick-purchase');
  var quickForm = document.getElementById('quick-form');
  var quickErrors = document.getElementById('quick-errors');
  var targetRow = null, targetAmount = '';

  function openQuick(row, product, unitValue, amountValue) {
    targetRow = row;
    targetAmount = amountValue || '';
    quickForm.reset();
    quickErrors.hidden = true;
    if (product) quickForm.querySelector('[name="product"]').value = product;
    if (unitValue) quickForm.querySelector('[name="unit"]').value = unitValue;
    if (dialog.showModal) dialog.showModal(); else dialog.setAttribute('open', '');
    quickForm.querySelector(product ? '[name="supplier_id"]' : '[name="product"]').focus();
  }
  function closeQuick() {
    if (dialog.close) dialog.close(); else dialog.removeAttribute('open');
  }
  dialog.querySelectorAll('[data-close]').forEach(function (b) { b.addEventListener('click', closeQuick); });

  quickForm.addEventListener('submit', function (e) {
    e.preventDefault();
    var button = quickForm.querySelector('[type="submit"]');
    button.disabled = true;
    fetch(quickForm.action, { method: 'POST', body: new FormData(quickForm), credentials: 'same-origin',
                              headers: { 'Accept': 'application/json' } })
      .then(function (r) { return r.json(); })
      .catch(function () {
        return { ok: false, errors: ['That didn’t save. You may have been logged out: reload the page and try again.'] };
      })
      .then(function (result) {
        button.disabled = false;
        if (!result.ok) {
          quickErrors.innerHTML = '';
          result.errors.forEach(function (msg) { quickErrors.appendChild(el('p', '', msg)); });
          quickErrors.hidden = false;
          quickErrors.scrollIntoView({ block: 'nearest' });
          return;
        }
        var p = result.purchase;
        data.usable.push(p);
        byId[p.id] = p;
        var row = targetRow || emptyRow();
        row.pickerChoose(p);
        if (targetAmount) row.pickerAmount.value = targetAmount;
        closeQuick();
        row.pickerAmount.focus();
      });
  });

  // "+ Log new purchase" buttons next to recipe ingredients with no stock.
  document.querySelectorAll('[data-quick-log]').forEach(function (b) {
    b.addEventListener('click', function () {
      openQuick(emptyRow(), b.dataset.product, b.dataset.unit, b.dataset.amount);
    });
  });
})();
