// snapadmin/static/snapadmin/js/language_switcher.js
//
// Submits the language form as soon as a language is picked. A file rather than an onchange
// attribute, so a strict Content-Security-Policy allows it.

(function () {
    "use strict";

    if (window.SnapAdminLanguageSwitcher) return; // the switcher may be included twice
    window.SnapAdminLanguageSwitcher = true;

    document.addEventListener("change", function (event) {
        var target = event.target;
        if (target.matches && target.matches("[data-snap-autosubmit]")) target.form.submit();
    });
})();
