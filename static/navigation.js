(() => {
    const navs = document.querySelectorAll(".app-nav, .mobile-nav");

    navs.forEach((nav) => {
        const setActive = (link) => {
            nav.querySelectorAll("a.active").forEach((activeLink) => {
                activeLink.classList.remove("active");
            });
            link.classList.add("active");
        };

        const syncWithHash = () => {
            const currentUrl = new URL(window.location.href);
            const matchingLink = Array.from(nav.querySelectorAll("a")).find((link) => {
                const targetUrl = new URL(link.href, currentUrl);
                return targetUrl.origin === currentUrl.origin
                    && targetUrl.pathname === currentUrl.pathname
                    && targetUrl.hash === currentUrl.hash;
            });
            if (matchingLink) {
                setActive(matchingLink);
            }
        };

        nav.addEventListener("click", (event) => {
            if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
                return;
            }
            const link = event.target.closest("a");
            if (link && nav.contains(link)) {
                setActive(link);
            }
        });

        window.addEventListener("hashchange", syncWithHash);
        window.addEventListener("popstate", syncWithHash);
        syncWithHash();
    });
})();
