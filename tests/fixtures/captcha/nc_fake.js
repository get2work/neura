// Aliyun NoCaptcha PC (g.alicdn.com/sd/ncpc/nc.js, nc_pc.js) reduced to what captcha.py looks at: the nc_<i>_ DOM of
// the slider, and the hard block. It does not react to a drag. Parameters (query string):
//   mode=ok        a slider that waits           mode=blocknow  the hard block (code 300): .errloading with (error:XXXXXX)
//   mode=nowidget  never render a slider
(function () {
  const mode = new URLSearchParams(location.search).get('mode') || 'ok';
  const pre = 'nc_1_';
  const top = window.top;
  if (top !== window) top.__watch(document, 'punish');
  const root = window.__ncRoot;

  const css = document.createElement('style');
  // The rules of nc_pc.js's own stylesheet that decide geometry and stacking (handle z 2 over text z 1).
  css.textContent = [
    '.nc_wrapper { width: 300px; }',
    '.nc_scale { width: auto; height: 34px; background: #e8e8e8; position: relative; margin: 0; padding: 0; }',
    '.nc_scale .nc_bg { position: absolute; height: 100%; left: 0; width: 0; background: #7ac23c; }',
    '.nc_scale span { text-align: center; width: 40px; height: 32px; line-height: 32px; border: 1px solid #ccc;',
    '  position: absolute; left: 0; cursor: move; background: #fff; z-index: 2; }',
    '.nc_scale span.nc-lang-cnt { float: none; width: auto; height: auto; border: none; position: static;',
    '  cursor: inherit; background: none; z-index: 0; display: inline; }',
    '.nc_scale .scale_text { width: 100%; height: 100%; text-align: center; position: absolute; z-index: 1;',
    '  background: transparent; color: #9c9c9c; line-height: 34px; font-size: 12px; cursor: pointer; }',
    '.errloading { width: 290px; padding: 8px; border: 1px solid #f60; }',
  ].join('\n');
  document.head.appendChild(css);

  if (mode === 'nowidget') {
    root.innerHTML = '<p>loading...</p>';
  } else if (mode === 'blocknow') {
    root.innerHTML = '<div class="errloading"><i class="nc_iconfont icon_warn">!</i>Sorry, we have detected unusual traffic. ' +
      'Please <a id="' + pre + 'refresh1" href="#refresh">refresh</a> and try again.(error:aB3xYz)</div>';
  } else {
    root.innerHTML =
      '<div id="' + pre + 'wrapper" class="nc_wrapper">' +
      '<div id="' + pre + 'n1t" class="nc_scale">' +
      '<div id="' + pre + '_bg" class="nc_bg"></div>' +
      '<span id="' + pre + 'n1z" class="nc_iconfont btn_slide">&gt;</span>' +
      '<div id="' + pre + '_scale_text" class="scale_text"><span class="nc-lang-cnt">Please slide to verify</span></div>' +
      '</div></div>' +
      '<a id="' + pre + 'refresh1" href="#refresh" style="display:block;margin-top:8px">refresh</a>';
  }
  top.__rendered = true;
})();
