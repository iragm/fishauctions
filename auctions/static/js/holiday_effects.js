/*
 * Small holiday touches on auction.fish's own pages: a hat on the navbar brand, and a short effect
 * (confetti, fireworks) on every page load. Snow is the exception: the first page of the day only.
 *
 * base.html loads this everywhere except a club's own website and the app; the auctioneer's live
 * pages empty {% block holiday_effects %}. The date is the browser's own, so each visitor gets
 * the holiday on their calendar. Under prefers-reduced-motion only the hat stays (it doesn't move).
 * Nothing here takes a click or covers a button: every layer is pointer-events: none.
 * ?holiday=<name> previews one on any day, snow included every time.
 */
(function () {
    'use strict';

    function easterSunday(y) {
        // Anonymous Gregorian computus.
        var a = y % 19, b = Math.floor(y / 100), c = y % 100, d = Math.floor(b / 4), e = b % 4;
        var f = Math.floor((b + 8) / 25), g = Math.floor((b - f + 1) / 3);
        var h = (19 * a + b - d - g + 15) % 30, i = Math.floor(c / 4), k = c % 4;
        var l = (32 + 2 * e + 2 * i - h - k) % 7, m = Math.floor((a + 11 * h + 22 * l) / 451);
        var month = Math.floor((h + l - 7 * m + 114) / 31), day = ((h + l - 7 * m + 114) % 31) + 1;
        return new Date(y, month - 1, day);
    }

    function sameDay(a, b) {
        return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
    }

    function holidayOn(now) {
        var y = now.getFullYear(), m = now.getMonth() + 1, d = now.getDate();
        if ((m === 12 && d === 31) || (m === 1 && d === 1)) return 'newyear';
        if (m === 2 && (d === 13 || d === 14)) return 'valentine';
        if (m === 3 && d === 17) return 'stpatrick';
        var easter = easterSunday(y), eve = new Date(y, easter.getMonth(), easter.getDate() - 1);
        if (sameDay(now, easter) || sameDay(now, eve)) return 'easter';
        if (m === 7 && (d === 3 || d === 4)) return 'july4';
        if (m === 10 && (d === 30 || d === 31)) return 'halloween';
        if (m === 11) {
            // The fourth Thursday, and the Friday after it.
            var thursday = 1 + ((4 - new Date(y, 10, 1).getDay() + 7) % 7) + 21;
            if (d === thursday || d === thursday + 1) return 'thanksgiving';
        }
        if (m === 12 && d >= 20 && d <= 26) return 'christmas';
        return null;
    }

    var HATS = {
        santa: '<svg width="34" height="30" viewBox="0 0 34 30"><path d="M4 24C6 12 14 3 24 5c4 1 6 5 7 10-4-4-8-4-10-1z" fill="#c0392b"/><rect x="1" y="22" width="26" height="7" rx="3.5" fill="#fff"/><circle cx="30" cy="16" r="3.6" fill="#fff"/></svg>',
        party: '<svg width="24" height="32" viewBox="0 0 24 32"><path d="M12 3 22 30H2z" fill="#2fa4e7"/><path d="M8 14l9 3M5 22l14 4" stroke="#f1c40f" stroke-width="3"/><circle cx="12" cy="3" r="3" fill="#e74c3c"/></svg>',
        topper: '<svg width="32" height="30" viewBox="0 0 32 30"><rect x="7" y="2" width="18" height="22" rx="2" fill="#1e8449"/><rect x="7" y="17" width="18" height="4" fill="#111"/><rect x="13.5" y="16.5" width="5" height="5" fill="none" stroke="#f1c40f" stroke-width="1.5"/><rect x="1" y="23" width="30" height="5" rx="2.5" fill="#1e8449"/></svg>',
        witch: '<svg width="38" height="32" viewBox="0 0 38 32"><path d="M10 25 18 2c4 4 6 3 9 8-4-2-5 0-5 3l3 12z" fill="#2c2c2c"/><path d="M12 21h13l1 4H11z" fill="#8e44ad"/><ellipse cx="19" cy="26.5" rx="18" ry="4" fill="#2c2c2c"/></svg>',
        pilgrim: '<svg width="32" height="28" viewBox="0 0 32 28"><path d="M8 4h16l2 18H6z" fill="#2c2c2c"/><rect x="7" y="15" width="18" height="4" fill="#5d4037"/><rect x="13" y="14" width="6" height="6" fill="none" stroke="#f1c40f" stroke-width="1.6"/><rect x="1" y="21" width="30" height="5" rx="2.5" fill="#2c2c2c"/></svg>',
        bunny: '<svg width="32" height="32" viewBox="0 0 32 32"><ellipse cx="11" cy="10" rx="4.4" ry="8.5" fill="#e8e8e8" transform="rotate(-14 11 10)"/><ellipse cx="11" cy="11" rx="2" ry="5.5" fill="#f5b7c5" transform="rotate(-14 11 11)"/><ellipse cx="23" cy="13" rx="4.2" ry="8" fill="#e8e8e8" transform="rotate(58 23 13)"/><ellipse cx="23" cy="13" rx="1.9" ry="5" fill="#f5b7c5" transform="rotate(58 23 13)"/><circle cx="15" cy="24" r="8.5" fill="#e8e8e8"/><circle cx="12" cy="22.5" r="1.4" fill="#222"/><circle cx="18" cy="22.5" r="1.4" fill="#222"/><ellipse cx="15" cy="25.5" rx="1.5" ry="1.1" fill="#e98aa0"/><circle cx="9.5" cy="26" r="1.6" fill="#f5b7c5" opacity=".6"/><circle cx="20.5" cy="26" r="1.6" fill="#f5b7c5" opacity=".6"/></svg>'
    };

    function rand(a, b) { return a + Math.random() * (b - a); }
    function pick(list) { return list[Math.floor(Math.random() * list.length)]; }
    var confettiColors = ['#f1c40f', '#e74c3c', '#2fa4e7', '#00bc8c', '#e67e22', '#fff'];
    var shapes = {
        confetti: function () { return '<svg width="7" height="11"><rect width="7" height="11" rx="1" fill="' + pick(confettiColors) + '"/></svg>'; },
        flake: function () { var s = Math.round(rand(8, 15)); return '<svg width="' + s + '" height="' + s + '" viewBox="-10 -10 20 20" stroke="#fff" stroke-width="1.6" stroke-linecap="round"><path d="M0-9v18M-7.8-4.5l15.6 9M-7.8 4.5l15.6-9"/></svg>'; },
        heart: function () { return '<svg width="14" height="13" viewBox="0 0 20 18"><path d="M10 17C-6 7 3-4 10 3c7-7 16 4 0 14z" fill="#e2756a"/></svg>'; },
        dot: function (color) { return '<svg width="5" height="5"><circle cx="2.5" cy="2.5" r="2.5" fill="' + color + '"/></svg>'; }
    };

    var layer = null, running = 0;
    function sprite(html, frames, options) {
        if (!layer) {
            layer = document.createElement('div');
            layer.setAttribute('aria-hidden', 'true');
            layer.style.cssText = 'position:fixed;inset:0;pointer-events:none;overflow:hidden;z-index:1040';
            document.body.appendChild(layer);
        }
        var el = document.createElement('div');
        el.style.cssText = 'position:absolute;left:0;top:0;will-change:transform';
        el.innerHTML = html;
        layer.appendChild(el);
        running++;
        options.fill = 'both';
        el.animate(frames, options).onfinish = function () {
            el.remove();
            if (--running === 0 && layer) { layer.remove(); layer = null; }
        };
    }

    function brandCenter(brand) {
        var r = brand.getBoundingClientRect();
        return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    }

    function confetti(brand) {
        var p = brandCenter(brand);
        for (var i = 0; i < 40; i++) {
            var a = rand(0, Math.PI * 2), power = rand(60, 150), ex = p.x + Math.cos(a) * power, ey = p.y + Math.abs(Math.sin(a)) * power * 0.7 + 10;
            sprite(shapes.confetti(), [
                { transform: 'translate(' + p.x + 'px,' + p.y + 'px)', opacity: 1 },
                { transform: 'translate(' + ex + 'px,' + ey + 'px) rotate(' + rand(-200, 200) + 'deg)', opacity: 1, offset: 0.35 },
                { transform: 'translate(' + (ex + rand(-15, 15)) + 'px,' + (ey + rand(90, 160)) + 'px) rotate(' + rand(-400, 400) + 'deg)', opacity: 0 }
            ], { duration: rand(1800, 2600), easing: 'cubic-bezier(.2,.7,.4,1)' });
        }
    }

    function snow() {
        var w = window.innerWidth, h = window.innerHeight;
        for (var i = 0; i < 40; i++) {
            var x = rand(0, w), dx = rand(-60, 60), spin = rand(-360, 360);
            sprite(shapes.flake(), [
                { transform: 'translate(' + x + 'px,-30px)', opacity: 0 },
                { opacity: 1, offset: 0.1 },
                { transform: 'translate(' + (x + dx / 2) + 'px,' + (h / 2) + 'px) rotate(' + (spin / 2) + 'deg)' },
                { transform: 'translate(' + (x + dx) + 'px,' + (h + 20) + 'px) rotate(' + spin + 'deg)', opacity: 0.8 }
            ], { duration: rand(6000, 9000), delay: rand(0, 9000), easing: 'linear' });
        }
    }

    function firework(x, y, colors, delay) {
        var h = window.innerHeight;
        sprite(shapes.dot('#fff'), [
            { transform: 'translate(' + x + 'px,' + h + 'px)', opacity: 0.9 },
            { transform: 'translate(' + x + 'px,' + y + 'px)', opacity: 0.4 }
        ], { duration: 700, delay: delay, easing: 'ease-out' });
        for (var i = 0; i < 18; i++) {
            var a = i / 18 * Math.PI * 2, c = Math.cos(a), s = Math.sin(a);
            sprite(shapes.dot(colors[i % colors.length]), [
                { transform: 'translate(' + x + 'px,' + y + 'px)', opacity: 0 },
                { transform: 'translate(' + x + 'px,' + y + 'px)', opacity: 1, offset: 0.01 },
                { transform: 'translate(' + (x + c * 60) + 'px,' + (y + s * 60) + 'px)', opacity: 1, offset: 0.6 },
                { transform: 'translate(' + (x + c * 68) + 'px,' + (y + s * 68 + 24) + 'px) scale(.3)', opacity: 0 }
            ], { duration: 1300, delay: delay + 700, easing: 'cubic-bezier(.1,.8,.3,1)' });
        }
    }

    function fireworks() {
        var w = window.innerWidth, colors = [['#e74c3c', '#fff'], ['#2e86c1', '#fff'], ['#e74c3c', '#2e86c1', '#fff']];
        [[0.3, 140, 0], [0.65, 170, 450], [0.45, 120, 900]].forEach(function (f, i) { firework(w * f[0], f[1], colors[i], f[2]); });
    }

    function heartsOnClick() {
        document.addEventListener('click', function (e) {
            if (!e.target.closest || !e.target.closest('button, .btn')) return;
            for (var i = 0; i < 3; i++) {
                var x = e.clientX - 7 + rand(-6, 6), y = e.clientY - 7;
                sprite(shapes.heart(), [
                    { transform: 'translate(' + x + 'px,' + y + 'px) scale(.4)', opacity: 1 },
                    { transform: 'translate(' + (x + rand(-12, 12)) + 'px,' + (y - 55) + 'px) scale(1.1)', opacity: 0 }
                ], { duration: 900, delay: i * 90, easing: 'ease-out' });
            }
        });
    }

    // Each hat sits on the brand's first letter; left/top/transform are per hat.
    function hat(brand, svg, css, still) {
        var el = document.createElement('span');
        el.className = 'holiday-hat';
        el.setAttribute('aria-hidden', 'true');
        el.style.cssText = 'position:absolute;pointer-events:none;line-height:0;' + css;
        el.innerHTML = svg;
        brand.style.position = 'relative';
        brand.style.zIndex = '0';
        brand.appendChild(el);
        if (!still && el.animate) {
            el.animate([{ translate: '0 -30px', rotate: '-40deg', opacity: 0 }, { translate: '0 0', rotate: '0deg', opacity: 1 }],
                { duration: 600, easing: 'cubic-bezier(.3,1.6,.5,1)' });
        }
    }

    // hat: [svg, css]; load: plays on every page load; daily: plays on the day's first page only;
    // always: set up on every page.
    var HOLIDAYS = {
        newyear: { hat: [HATS.party, 'left:-6px;top:-15px;transform:rotate(-18deg) scale(.8)'], load: confetti },
        valentine: { always: heartsOnClick },
        stpatrick: { hat: [HATS.topper, 'left:-10px;top:-13px;transform:rotate(-14deg) scale(.8)'] },
        easter: { hat: [HATS.bunny, 'left:-6px;top:-19px;z-index:-1;transform:scale(.85)'] },
        july4: { load: fireworks },
        halloween: { hat: [HATS.witch, 'left:-12px;top:-15px;transform:rotate(-12deg) scale(.8)'] },
        thanksgiving: { hat: [HATS.pilgrim, 'left:-10px;top:-12px;transform:rotate(-14deg) scale(.8)'] },
        christmas: { hat: [HATS.santa, 'left:-10px;top:-13px;transform:rotate(-14deg) scale(.8)'], daily: snow }
    };

    function start() {
        var preview = null;
        try { preview = new URLSearchParams(window.location.search).get('holiday'); } catch (e) { /* old browser */ }
        var name = HOLIDAYS.hasOwnProperty(preview) ? preview : holidayOn(new Date());
        var holiday = name && HOLIDAYS[name];
        if (!holiday) return;
        var still = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        var brand = document.querySelector('.navbar .navbar-brand');
        if (holiday.hat && brand) hat(brand, holiday.hat[0], holiday.hat[1], still);
        if (still || !Element.prototype.animate) return;
        if (holiday.always) holiday.always();
        if (holiday.load) holiday.load(brand || document.body);
        if (holiday.daily) {
            var key = 'holidayEffect', today = name + ':' + new Date().toDateString(), seen = null;
            try { seen = window.localStorage.getItem(key); window.localStorage.setItem(key, today); } catch (e) { seen = today; }
            if (seen !== today || preview) holiday.daily();
        }
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
    else start();
})();
