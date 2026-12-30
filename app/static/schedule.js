'use strict';
(() => {
  const form = document.querySelector('.schedule-editor');
  const fields = form.elements;
  const preview = document.querySelector('#strip-preview');
  const months = 'января февраля марта апреля мая июня июля августа сентября октября ноября декабря'.split(' ');
  function day(value) {
    return Number(value.slice(8,10)) + ' ' + months[Number(value.slice(5,7))-1];
  }
  function refresh() {
    const start = fields.pause_start.value, end = fields.pause_end.value;
    let hours = '{график}';
    if (start && end) {
      hours = start.slice(0,10) === end.slice(0,10)
        ? day(start) + ' перерыв с ' + start.slice(11) + ' до ' + end.slice(11)
        : day(start) + ' работаем до ' + start.slice(11) + ' · ' + day(end) + ' открываемся в ' + end.slice(11);
    }
    const bg = fields.strip_color.value;
    const [r,g,b] = bg.slice(1).match(/../g).map(x => parseInt(x,16)/255)
      .map(v => v <= .04045 ? v/12.92 : ((v+.055)/1.055)**2.4);
    preview.style.setProperty('--strip-bg', bg);
    preview.style.setProperty('--strip-ink', r*.2126 + g*.7152 + b*.0722 > .179 ? '#000' : '#fff');
    const title = preview.querySelector('strong'), text = preview.querySelector('.strip-copy');
    title.textContent = fields.strip_title.value.trim();
    text.textContent = fields.strip_text.value.trim().replaceAll('{график}', hours);
    if (fields.strip_text.value.trim() === '{график}') {
      text.replaceChildren(...hours.split(' · ').map(value => {
        const span = document.createElement('span');
        span.textContent = value;
        return span;
      }));
    }
    title.hidden = !title.textContent;
    text.hidden = !text.textContent;
    preview.querySelector('.strip-star').hidden = !fields.strip_snow.checked;
    preview.querySelector('.strip-arrow').hidden = !fields.strip_link.value.trim();
  }
  form.addEventListener('input', refresh);
  refresh();
})();
