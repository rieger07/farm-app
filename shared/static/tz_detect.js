// Browser timezone detection for Workspace Timezone settings & onboarding forms.
(function () {
  window.detectWorkspaceTimezone = function (selectId, statusId) {
    const sel = document.getElementById(selectId);
    const status = document.getElementById(statusId);
    if (!sel) return null;
    let detected = '';
    try {
      detected = (Intl.DateTimeFormat().resolvedOptions().timeZone || '').trim();
    } catch (_) {
      detected = '';
    }
    if (!detected) {
      if (status) {
        status.textContent = 'Could not detect browser timezone — please choose one from the list.';
      }
      return null;
    }

    let matched = false;
    for (let i = 0; i < sel.options.length; i++) {
      if (sel.options[i].value === detected) {
        matched = true;
        break;
      }
    }
    if (!matched) {
      let grp = sel.querySelector('optgroup[data-detected-tz="1"]');
      if (!grp) {
        grp = document.createElement('optgroup');
        grp.label = 'Detected from browser';
        grp.setAttribute('data-detected-tz', '1');
        sel.insertBefore(grp, sel.firstChild);
      } else {
        grp.innerHTML = '';
      }
      const opt = document.createElement('option');
      opt.value = detected;
      opt.textContent = detected + ' (Detected)';
      grp.appendChild(opt);
    }

    sel.value = detected;
    sel.dispatchEvent(new Event('change', { bubbles: true }));
    if (status) {
      const saved = (sel.dataset.savedTz || '').trim();
      status.textContent = saved === detected
        ? 'Detected ' + detected + ' (matches saved timezone).'
        : 'Detected ' + detected + ' — click Save timezone to apply.';
    }
    return detected;
  };

  window.fillDetectedTimezoneInputs = function () {
    let detected = '';
    try {
      detected = (Intl.DateTimeFormat().resolvedOptions().timeZone || '').trim();
    } catch (_) {
      return;
    }
    if (!detected) return;
    document.querySelectorAll('input[data-auto-tz="1"]').forEach(function (inp) {
      if (!inp.value) inp.value = detected;
    });
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', window.fillDetectedTimezoneInputs);
  } else {
    window.fillDetectedTimezoneInputs();
  }
})();
