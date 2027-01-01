// A handle at 50,160 of its captcha, 40 by 34 px. It follows the mouse as nc.js's does: mousedown on it, then the document's events.
(() => {
  const handle = document.getElementById('handle') || document.getElementById('aliyunCaptcha-sliding-slider');
  handle.style.cssText = 'position:absolute;left:50px;top:160px;width:40px;height:34px;background:#0a0';
  const box = document.querySelector('.box');
  const at = (e) => {
    const r = box ? box.getBoundingClientRect() : { left: 0, top: 0 };
    return { type: e.type, x: e.clientX - r.left, y: e.clientY - r.top, buttons: e.buttons, t: performance.timeOrigin + e.timeStamp,
      trusted: e.isTrusted, pointer: e.pointerType };
  };
  const tell = (data) => parent.postMessage(data, '*');
  for (const type of ['pointerdown', 'pointerup', 'pointermove']) {
    document.addEventListener(type, (e) => {
      const all = type === 'pointermove' ? e.getCoalescedEvents() : [];
      for (const one of all.length ? all : [e]) tell({ got: { ...at(one), type, buttons: e.buttons } });
    }, true);
  }
  let from = null;
  handle.addEventListener('mousedown', (e) => { from = e.clientX; });
  document.addEventListener('mousemove', (e) => { if (from !== null) handle.style.left = `${50 + Math.max(0, e.clientX - from)}px`; });
  document.addEventListener('mouseup', (e) => {
    if (from !== null && e.clientX - from >= 200) tell({ solved: true });
    from = null;
    handle.style.left = '50px';
  });
  tell({ ready: true });
})();
