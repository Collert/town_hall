// 100% progress isn't a completion until "Complete Module" is pressed: warn before leaving.
// The form carries data-guard="armed" (everything is done), or "after-lesson" (arms once
// this lesson's completion request, #lesson-complete-trigger, succeeds), plus the messages.
(function () {
    var form = document.getElementById('complete-module-form');
    if (!form || !form.dataset.guard) return;
    var button = form.querySelector('button[type="submit"]');
    var armed = form.dataset.guard === 'armed';
    var leaving = false;

    if (!armed) {
        document.body.addEventListener('htmx:afterRequest', function (e) {
            if (e.detail.elt && e.detail.elt.id === 'lesson-complete-trigger' && e.detail.successful) armed = true;
        });
    }

    function showButton() {
        button.scrollIntoView({ behavior: 'smooth', block: 'center' });
        button.classList.remove('complete-highlight');
        void button.offsetWidth; // restart the animation
        button.classList.add('complete-highlight');
        button.focus({ preventScroll: true });
    }

    form.addEventListener('submit', function () { leaving = true; });

    document.addEventListener('click', function (e) {
        var link = e.target.closest('a[href]');
        if (!armed || leaving || !link || e.defaultPrevented || link.target === '_blank' ||
            e.ctrlKey || e.metaKey || e.shiftKey || link.getAttribute('href').charAt(0) === '#') return;
        if (confirm(form.dataset.warning + '\n\n' + form.dataset.hint)) {
            e.preventDefault();
            showButton();
        } else {
            leaving = true;
        }
    });

    // Closing the tab, Back, etc. (browsers show their own generic text here).
    window.addEventListener('beforeunload', function (e) {
        if (!armed || leaving) return;
        e.preventDefault();
        e.returnValue = form.dataset.warning;
        setTimeout(showButton, 0);
    });
})();
