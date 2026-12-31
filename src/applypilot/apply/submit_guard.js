// Loaded into every page while the AI agent is driving Chrome. It swallows clicks
// on final submit buttons, so the agent can't send an application even by mistake.
// ApplyPilot turns it off when it hands the window over to the person.
(() => {
  if (window.__applypilotGuard) return;
  window.__applypilotGuard = { locked: true };

  const FINAL = /^(submit|send|finish|complete)( (my|your|this|the))?( job)?( (application|form))?$|\b(submit|send) (my |your |this |the )?(job )?application\b|^(review|save|agree|accept|sign|confirm)( and| &) (submit|send|apply)\b/i;
  const APPLY = /^(apply|apply now|apply for (this|the) (job|role|position))$/i;

  const label = (el) =>
    (el.getAttribute("aria-label") || el.innerText || el.value || el.textContent || "")
      .replace(/[^\p{L}\p{N}& ]+/gu, " ").replace(/\s+/g, " ").trim();

  const isFinal = (el) => {
    const form = el.form || el.closest("form");
    if (form && form.querySelector('input[type="password"]')) return false; // sign-in form
    const texts = [label(el), (el.innerText || el.value || "").replace(/\s+/g, " ").trim()];
    if (texts.some((t) => FINAL.test(t))) return true;
    // "Apply" opens a form on a job page, but sends it when it sits inside one
    const fields = form ? form.querySelectorAll('input:not([type="hidden"]), textarea, select').length : 0;
    return fields >= 2 && texts.some((t) => APPLY.test(t));
  };

  const stop = (event) => {
    if (!window.__applypilotGuard.locked) return;
    const path = event.type === "submit" ? [event.submitter] : event.composedPath();
    const button = path.find((n) => n instanceof Element &&
      n.matches('button, a, input[type="submit"], input[type="button"], input[type="image"], [role="button"]'));
    if (!button || !isFinal(button)) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    console.warn("ApplyPilot: submit blocked. Only the person can submit.");
  };
  for (const type of ["pointerdown", "mousedown", "pointerup", "mouseup", "touchstart", "touchend", "click", "submit"]) {
    window.addEventListener(type, stop, { capture: true, passive: false });
  }
})();
