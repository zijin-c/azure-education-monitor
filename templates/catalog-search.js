const productSearch = document.querySelector('#product-search');
const searchResult = document.querySelector('#product-search-result');
const normalize = (text) => text.normalize('NFKC').toLowerCase();
const groups = Array.from(document.querySelectorAll('[data-catalog-group]'), (group) => ({
    element: group,
    accounts: Array.from(group.querySelectorAll('[data-catalog-account]'), (account) => ({
        element: account,
        list: account.querySelector('.catalog-products'),
        products: Array.from(account.querySelectorAll('.catalog-products li'), (product) => ({
            element: product,
            name: normalize(product.textContent),
        })),
        wasOpen: false,
    })),
}));

let searching = false;
productSearch.addEventListener('input', () => {
    const terms = normalize(productSearch.value).trim().split(/\s+/).filter(Boolean);
    const active = terms.length > 0;
    let matchedProducts = 0;
    let matchedAccounts = 0;

    for (const group of groups) {
        let accountsInGroup = 0;
        for (const account of group.accounts) {
            if (!searching && active && account.list) account.wasOpen = account.list.open;

            let matches = 0;
            for (const product of account.products) {
                const match = terms.every((term) => product.name.includes(term));
                product.element.hidden = !match;
                if (match) matches++;
            }

            account.element.hidden = active && matches === 0;
            if (account.list && (active || searching)) account.list.open = active ? matches > 0 : account.wasOpen;
            if (matches) accountsInGroup++;
            matchedProducts += matches;
        }
        group.element.hidden = active && accountsInGroup === 0;
        matchedAccounts += accountsInGroup;
    }

    searchResult.textContent = active
        ? (matchedProducts ? `找到 ${matchedProducts} 项产品，分布在 ${matchedAccounts} 个账号` : '暂无匹配的产品')
        : '';
    searching = active;
});
