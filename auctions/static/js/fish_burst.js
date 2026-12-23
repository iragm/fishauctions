// A burst of little fish from one spot on the page, for the moment you win a lot.
// window.fishBurst(element) -- from the middle of element, or the middle of the screen when it is missing or scrolled away.
// Nothing happens for anyone who has asked their system for less motion.
(function () {
  var FISH = ['\u{1F41F}', '\u{1F420}', '\u{1F421}'];
  var COUNT = 24;

  window.fishBurst = function (element) {
    if (!document.body || !document.body.animate) { return; }
    if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) { return; }
    var x = window.innerWidth / 2;
    var y = window.innerHeight / 2;
    if (element && element.getBoundingClientRect) {
      var box = element.getBoundingClientRect();
      var onScreen = box.bottom > 0 && box.top < window.innerHeight && box.right > 0 && box.left < window.innerWidth;
      if ((box.width || box.height) && onScreen) {
        x = box.left + box.width / 2;
        y = box.top + box.height / 2;
      }
    }
    for (var i = 0; i < COUNT; i++) {
      var fish = document.createElement('span');
      fish.textContent = FISH[i % FISH.length];
      fish.setAttribute('aria-hidden', 'true');
      fish.style.cssText = 'position:fixed;left:' + x + 'px;top:' + y + 'px;font-size:' +
        (18 + Math.random() * 14) + 'px;pointer-events:none;z-index:2000;line-height:1;';
      document.body.appendChild(fish);
      var angle = Math.random() * Math.PI * 2;
      var distance = 80 + Math.random() * 160;
      var dx = Math.cos(angle) * distance;
      var dy = Math.sin(angle) * distance;
      // A fish swimming left is drawn facing left.
      var flip = dx < 0 ? 1 : -1;
      var animation = fish.animate([
        {transform: 'translate(-50%, -50%) scaleX(' + flip + ')', opacity: 1},
        {transform: 'translate(calc(-50% + ' + dx + 'px), calc(-50% + ' + dy + 'px)) scaleX(' + flip + ')', opacity: 1, offset: 0.6},
        {transform: 'translate(calc(-50% + ' + dx + 'px), calc(-50% + ' + (dy + 120) + 'px)) scaleX(' + flip + ')', opacity: 0}
      ], {duration: 1400 + Math.random() * 600, easing: 'cubic-bezier(.2,.7,.4,1)'});
      animation.onfinish = (function (node) { return function () { node.remove(); }; })(fish);
    }
  };
})();
