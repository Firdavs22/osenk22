'use strict';
for (const editor of document.querySelectorAll('.slide-editor')) {
  const fields = editor.elements;
  const sample = editor.querySelector('.poster-sample');
  const mobile = editor.querySelector('[data-poster-mobile]');
  const photo = sample.querySelector('.poster-photo');
  const saved = {};
  const uploads = {};
  let lastLayout = fields.layout.value;
  let defaults;
  for (const key of ['photo','mobile_photo']) {
    saved[key] = fields['remove_' + key]?.closest('label').previousElementSibling?.getAttribute('src');
    fields[key].addEventListener('change', () => {
      const file = fields[key].files[0];
      delete uploads[key];
      if (!file || file.size > 5*1024*1024 || !['image/png','image/jpeg','image/webp'].includes(file.type)) {
        refresh();
        return;
      }
      const reader = new FileReader();
      reader.onload = () => {
        if (fields[key].files[0] === file) {
          uploads[key] = reader.result;
          refresh();
        }
      };
      reader.readAsDataURL(file);
    });
  }
  function source(key) {
    return uploads[key] || (!fields['remove_' + key]?.checked && saved[key]);
  }
  function refresh() {
    const poster = fields.layout.value === 'poster';
    editor.querySelectorAll('[data-poster-options]').forEach(box => box.hidden = !poster);
    if (!poster && defaults) {
      if (fields.button_color.value === '#09090b') fields.button_color.value = defaults.color;
      if (fields.overlay.value === '0') fields.overlay.value = defaults.overlay;
      defaults = null;
    }
    if (poster && lastLayout !== 'poster') {
      defaults = {color: fields.button_color.value, overlay: fields.overlay.value};
      if (fields.button_color.value === '#ad3529') fields.button_color.value = '#09090b';
      if (fields.overlay.value === '30') fields.overlay.value = '0';
    }
    lastLayout = fields.layout.value;
    if (!poster) return;
    sample.className = 'banner-poster poster-sample align-' + fields.text_align.value;
    sample.classList.toggle('mobile-preview', mobile.checked);
    const src = (mobile.checked && source('mobile_photo')) || source('photo') || source('mobile_photo');
    photo.hidden = !src;
    if (src && photo.getAttribute('src') !== src) photo.src = src;
    const colors = {'banner-text':'text_color','banner-button':'button_color','banner-button-text':'button_text_color','poster-accent':'poster_accent'};
    for (const [prop,key] of Object.entries(colors)) sample.style.setProperty('--'+prop, fields[key].value);
    sample.style.setProperty('--poster-scale', Math.max(65, Math.min(125, Number(fields.poster_size.value)))/100);
    sample.style.setProperty('--banner-shade', Math.max(0, Math.min(80, Number(fields.overlay.value)))/100);
    function set(selector,key) {
      const el = sample.querySelector(selector);
      el.textContent = fields[key].value.trim();
      el.hidden = !el.textContent || !fields.show_text.checked;
    }
    set('.poster-kicker','poster_kicker');
    set('.poster-title > span:first-child','title');
    set('.poster-line','poster_line');
    set('.poster-desc','subtitle');
    set('.poster-price','poster_price');
    const price = sample.querySelector('.poster-price');
    if (price.textContent.toLowerCase().startsWith('от ')) {
      const prefix = document.createElement('small');
      prefix.textContent = 'от';
      price.replaceChildren(prefix,price.textContent.slice(2));
    }
    sample.querySelector('.poster-title').hidden = !fields.show_text.checked;
    sample.querySelector('.poster-line').classList.toggle('highlight',fields.poster_highlight.checked);
    sample.querySelector('.poster-cta').hidden = !fields.show_button.checked;
    sample.querySelector('.poster-cta span').textContent = fields.button.value;
  }
  editor.addEventListener('input', refresh);
  editor.addEventListener('change', refresh);
  refresh();
}
