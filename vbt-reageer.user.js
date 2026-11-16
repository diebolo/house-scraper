// ==UserScript==
// @name         vb&t reageer helper
// @namespace    huis-tools
// @version      1.3
// @description  On vb&t react pages: tick the privacy statement, optionally fill a note, scroll to the captcha. You solve the captcha and click Verstuur yourself.
// @match        https://vbth.eye-move.nl/Contact/WoningReactie.html*
// @match        https://vbth.eye-move.nl/Contact.aspx*
// @run-at       document-idle
// @grant        GM_xmlhttpRequest
// @connect      raspi.tail3ad68b.ts.net
// ==/UserScript==

(function () {
  'use strict';

  // Optional text for "Toelichting / explanation". Leave '' to keep it empty.
  const TOELICHTING = `Beste,

Mijn vriend en ik zijn op zoek naar een leuk plekje in de bruizende stad!
Dankjewel!

Marijn & Dielof`;

  // Map server on the raspi (reachable over Tailscale) that keeps the database
  const TRACKER = 'https://raspi.tail3ad68b.ts.net/api/reacted';
  const PENDING_KEY = 'vbt-helper-pending';

  const woningId = new URLSearchParams(location.search).get('WoningID');

  function markReacted(id) {
    GM_xmlhttpRequest({
      method: 'POST', url: TRACKER, headers: { 'Content-Type': 'application/json' },
      data: JSON.stringify({ woningId: id, reacted: true }),
      onload: r => banner(r.status === 200 ? '✓ Reaction sent and saved in your listings database.'
                                           : '✓ Reaction sent (database: server error ' + r.status + ')', '#2b8a3e'),
      onerror: () => banner('✓ Reaction sent. Map server (raspi) unreachable, so it was NOT saved in the database.', '#e8590c'),
    });
  }

  const banner = (msg, color) => {
    let b = document.getElementById('vbt-helper-banner');
    if (!b) {
      b = document.createElement('div');
      b.id = 'vbt-helper-banner';
      Object.assign(b.style, {
        position: 'fixed', top: '10px', left: '50%', transform: 'translateX(-50%)', zIndex: 99999,
        padding: '8px 16px', borderRadius: '6px', color: '#fff', font: '14px system-ui, sans-serif',
        boxShadow: '0 2px 8px rgba(0,0,0,.3)'
      });
      document.body.appendChild(b);
    }
    b.style.background = color;
    b.textContent = msg;
  };

  function run() {
    const privacy = document.querySelector('input[type=checkbox][id^="Main_MustAccept"]');
    const submit = document.getElementById('Main_Update');
    let pending = null;
    try { pending = sessionStorage.getItem(PENDING_KEY); sessionStorage.removeItem(PENDING_KEY); } catch (e) {}

    if (!privacy || !submit) {
      // No form: not logged in, or this is the confirmation page after submitting.
      if (/inloggen/i.test(document.body.innerText)) banner('vb&t helper: not logged in, log in first', '#c92a2a');
      else if (pending) markReacted(pending);
      return;
    }
    if (pending) banner('vb&t helper: the form came back, so the reaction was probably NOT sent. Check the page for errors.', '#e8590c');

    // When you click Verstuur with the captcha solved, remember this listing; the next
    // page load decides whether it worked (form gone = sent).
    const remember = () => {
      const token = document.querySelector('[name="g-recaptcha-response"]');
      if (woningId && (!token || token.value)) {
        try { sessionStorage.setItem(PENDING_KEY, woningId); } catch (e) {}
      }
    };
    // ASP.NET may submit via script (no submit event), so listen to the button too
    submit.addEventListener('click', remember, true);
    submit.closest('form')?.addEventListener('submit', remember);

    if (!privacy.checked) privacy.click(); // click() so the page's own handlers run

    const note = document.getElementById('Main_Vraag_Vraag');
    if (note && TOELICHTING && !note.value.trim()) {
      note.value = TOELICHTING;
      note.dispatchEvent(new Event('input', { bubbles: true }));
      note.dispatchEvent(new Event('change', { bubbles: true }));
    }

    // Warn about required fields that are empty (normally prefilled from your account)
    const required = ['Main_Voorletters_Voorletters', 'Main_Naam_Naam', 'Main_Emailadres_Emailadres', 'Main_Tel_Prive_Tel_Prive'];
    const empty = required.filter(id => { const e = document.getElementById(id); return e && !e.value.trim(); });

    submit.style.outline = '4px solid #d6336c';
    const captcha = document.querySelector('iframe[title*="reCAPTCHA" i], iframe[src*="recaptcha"]');
    (captcha || submit).scrollIntoView({ behavior: 'smooth', block: 'center' });

    if (empty.length) banner('vb&t helper: privacy ticked, but some required fields are empty!', '#e8590c');
    else if (!pending) banner('✓ Privacy ticked. Solve the captcha, then click Verstuur.', '#2b8a3e');
  }

  // The form can render a little after load; retry briefly.
  let tries = 0;
  const t = setInterval(() => {
    tries++;
    if (document.getElementById('Main_Update') || tries > 20) { clearInterval(t); run(); }
  }, 250);
})();
