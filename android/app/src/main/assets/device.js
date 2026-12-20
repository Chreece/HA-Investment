import revision from "./revision.js";
import theme from "./theme.js";

const labels = {
    en: {
        incomplete:"Some quotes are unavailable. Portfolio totals are hidden until prices return.",
        title:"Investments", start:"Add your first investment", intro:"Search by name or ticker, then enter your purchase and fees.",
        placeholder:"Name or ticker", indications:"Indications", detail:"Explore a budget using historical prices and your risk limits.",
        local:"Portfolio stored on this device", auto:"Device language", backup:"Portfolio backup", save:"Export", load:"Import portfolio",
        notice:"Export saves an unencrypted JSON file. Keep it private. Import accepts a single portfolio on an empty device.",
        saved:"Backup saved", restored:"Portfolio imported", offline:"Offline · Market data is unavailable",
        importPrompt:"Import one portfolio into this empty app? Its preferences will replace this device’s settings.",
        exportPrompt:"Save a readable copy of your transactions and settings? Choose a private location."
    },
    de: {
        incomplete:"Einige Kurse fehlen. Die Gesamtsumme erscheint, sobald alle Kurse verfügbar sind.",
        title:"Investments", start:"Erste Anlage hinzufügen", intro:"Suche nach Name oder Kürzel und trage Kaufpreis und Gebühren ein.",
        placeholder:"Name oder Kürzel", indications:"Indikationen", detail:"Budget mit historischen Kursen und deinen Risikogrenzen analysieren.",
        local:"Portfolio auf diesem Gerät gespeichert", auto:"Gerätesprache", backup:"Portfolio sichern", save:"Exportieren", load:"Portfolio importieren",
        notice:"Die JSON-Datei ist unverschlüsselt. Bewahre sie sicher auf. Der Import ist nur bei leerem Portfolio möglich.",
        saved:"Sicherung gespeichert", restored:"Portfolio importiert", offline:"Offline · Marktdaten nicht verfügbar",
        importPrompt:"Ein Portfolio importieren? Die Einstellungen auf diesem Gerät werden überschrieben.",
        exportPrompt:"Eine lesbare Kopie deiner Transaktionen und Einstellungen speichern? Wähle einen privaten Speicherort."
    },
    el: {
        incomplete:"Λείπουν τιμές. Το σύνολο θα εμφανιστεί μόλις ενημερωθούν όλες οι τιμές.",
        title:"Επενδύσεις", start:"Πρόσθεσε την πρώτη επένδυση", intro:"Αναζήτησε όνομα ή σύμβολο και συμπλήρωσε την αγορά και τις χρεώσεις.",
        placeholder:"Όνομα ή σύμβολο", indications:"Ενδείξεις", detail:"Δες πώς κατανέμεται ένα ποσό με βάση τις ιστορικές τιμές και τα όρια κινδύνου σου.",
        local:"Το χαρτοφυλάκιο παραμένει στη συσκευή", auto:"Γλώσσα συσκευής", backup:"Αντίγραφο ασφαλείας", save:"Εξαγωγή", load:"Εισαγωγή χαρτοφυλακίου",
        notice:"Το αρχείο JSON δεν είναι κρυπτογραφημένο. Φύλαξέ το σε ασφαλές σημείο. Η εισαγωγή απαιτεί άδειο χαρτοφυλάκιο.",
        saved:"Το αντίγραφο αποθηκεύτηκε", restored:"Η εισαγωγή ολοκληρώθηκε", offline:"Χωρίς σύνδεση · Δεν υπάρχουν νέες τιμές",
        importPrompt:"Να εισαχθεί ένα χαρτοφυλάκιο και να αντικατασταθούν οι ρυθμίσεις της συσκευής;",
        exportPrompt:"Το αρχείο θα περιέχει τις συναλλαγές και τις ρυθμίσεις σου σε αναγνώσιμη μορφή. Συνέχεια;"
    }
};

const paths = {
    refresh:"M20 5v6h-6 M4 19v-6h6 M20 11a8 8 0 0 0-14-4 M4 13a8 8 0 0 0 14 4",
    settings:"M3 6h4m4 0h10 M3 12h10m4 0h4 M3 18h4m4 0h10 M7 6a2 2 0 1 0 4 0a2 2 0 1 0-4 0 M13 12a2 2 0 1 0 4 0a2 2 0 1 0-4 0 M7 18a2 2 0 1 0 4 0a2 2 0 1 0-4 0",
    search:"M16 16l5 5 M17.5 10.5a7 7 0 1 1-14 0a7 7 0 1 1 14 0",
    signal:"M3 18l6-7 4 3 8-10 M14 4h7v7 M3 21h18",
    next:"M9 6l6 6-6 6",
    locked:"M6 10h12v10H6z M8 10V7a4 4 0 0 1 8 0v3 M12 14v2"
};
function icon(name, size=22) {
    return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${paths[name]}"/></svg>`;
}

function decorate(panel, request) {
    const root = panel.shadowRoot, q = selector => root.querySelector(selector);
    const copy = labels[panel._lang] || labels.en;
    const empty = !panel._portfolio?.holdings?.length;
    const canImport = empty && !panel._portfolio?.holding_providers?.length
        && !Object.keys(panel._portfolio?.category_expenses || {}).length;
    document.querySelector("#network").textContent = copy.offline;
    document.documentElement.lang = panel._lang;
    if (q("h1")) q("h1").textContent = labels[panel._lang]?.title || panel.t("title");
    if (q("#refresh")) q("#refresh").innerHTML = '<span class="refresh-glyph">'+icon("refresh")+'</span>';
    if (q("#settings")) {
        q("#settings").innerHTML = icon("settings");
        q("#settings").ariaLabel = panel.t("settings");
    }
    const search = q(".search-wrap");
    if (search) {
        q(".search-box span").outerHTML = icon("search",20);
        q("#search").placeholder = copy.placeholder;
        q("#search").setAttribute("aria-label", copy.placeholder);
        if (empty) {
            q(".page").classList.add("start");
            q(".hero").insertAdjacentHTML("beforeend", `<svg class="hero-art" viewBox="0 0 160 140" preserveAspectRatio="xMaxYMid slice" aria-hidden="true">
                <g transform="translate(113 78) rotate(-68)" fill="none">
                <circle r="65" stroke="#61ddba" stroke-width="1" opacity=".3"/>
                <circle r="53" stroke="#68e5bd" stroke-width="13" stroke-dasharray="186 147" stroke-linecap="round"/>
                <circle r="53" stroke="#81acff" stroke-width="13" stroke-dasharray="67 266" stroke-dashoffset="-210" stroke-linecap="round"/>
                <circle r="53" stroke="#ffc884" stroke-width="13" stroke-dasharray="11 322" stroke-dashoffset="-303" stroke-linecap="round"/>
                <circle r="34" stroke="#c3ece1" stroke-width="1" opacity=".35"/>
                <circle r="84" stroke="#61ddba" opacity=".15"/></g></svg>`);
            search.insertAdjacentHTML("beforebegin",`<div class="phone-intro"><h2>${copy.start}</h2><p class="phone-caption">${copy.intro}</p></div>`);
        }
        if (panel._portfolio?.incomplete_valuation) {
            q(".hero-meta").textContent = copy.incomplete;
            q(".hero-meta").classList.add("missing-prices");
            q(".portfolio-analytics")?.remove();
        }
        const analysis = q("#indication");
        if (analysis) {
            analysis.className = "device-card";
            analysis.innerHTML = `<span class="glyph">${icon("signal")}</span><span><strong>${copy.indications}</strong><small>${copy.detail}</small></span>${icon("next",18)}`;
            analysis.setAttribute("aria-label", copy.indications);
            if (empty) search.after(analysis);
            else q(".hero").before(analysis);
        }
        const page = q(".page");
        page.insertAdjacentHTML("beforeend",`<div class="phone-footer">${icon("locked",16)}${copy.local}</div>`);
        if (canImport) page.insertAdjacentHTML("beforeend",`<button class="phone-import" data-file="import">${copy.load}</button>`);
    }
    q("#indication-gate")?.remove();
    // Contribution analysis uses holdings only to select or exclude exact matches.
    q(".indication-modal > p:first-of-type")?.remove();
    if (panel._indicationDraft?.scope === "discover") q(".candidate-source small")?.remove();
    for (const entry of root.querySelectorAll(".indication-glossary details")) {
        const name = entry.querySelector("summary")?.textContent.trim();
        if (name === panel.t("indicationMode") || name === panel.t("aiTask")) entry.remove();
    }
    q("#remote-privacy-enabled")?.closest(".setting-field")?.remove();
    q('[name="indication_mode"]')?.closest("label")?.remove();
    q(".source-update-settings")?.remove();
    if (q("#ui-language")) q("#ui-language").options[0].textContent = copy.auto;
    q(".automation-entities")?.replaceWith(backupSection(copy,canImport));
    for (const button of root.querySelectorAll("[data-file]")) {
        button.onclick = async () => {
            const importing = button.dataset.file === "import";
            if (!confirm(importing ? copy.importPrompt : copy.exportPrompt)) return;
            try {
                if (!await request({type:"device/"+button.dataset.file})) return;
                if (importing) {
                    panel._indicationPreferencesLoaded = false;
                    panel._settings = false;
                    panel._searchCurrency = null;
                    panel._search = "";
                    panel._results = [];
                    panel._dashboardHistory = null;
                    await panel.bootstrapPortfolio();
                }
                alert(importing ? copy.restored : copy.saved);
            } catch (error) { alert(error.message); }
        };
    }
}

function backupSection(copy, empty) {
    const section = document.createElement("section");
    section.className = "backup";
    section.innerHTML = `<strong>${copy.backup}</strong><small>${copy.notice}</small>
        <div><button class="secondary-btn" data-file="export">${copy.save}</button>
        ${empty ? '<button class="secondary-btn" data-file="import">'+copy.load+'</button>' : ''}</div>`;
    return section;
}

function back(panel, request) {
    const root = panel.shadowRoot;
    const close = root.querySelector(".help-open, [data-close-indication-disclaimer], [data-close-indication], [data-close-add], #close-settings, [data-close-trend]");
    if (close) close.click();
    else if (panel._search) {
        const input = root.getElementById("search");
        input.value = "";
        input.dispatchEvent(new Event("input"));
    } else request({type:"device/exit"});
}

export async function start(port, country) {
    await import("./investment-panel-indications.js?asset_revision="+encodeURIComponent(revision));
    let sequence=0;
    const pending = new Map();
    function request(message) {
        return new Promise((resolve,reject) => {
            const id = ++sequence;
            const payload = JSON.stringify({id,message});
            if (payload.length > 1024*1024) return reject(new Error("Request too large"));
            pending.set(id, {resolve,reject});
            port.postMessage(payload);
        });
    }
    const panel = document.createElement("investment-panel-"+revision.split("-").pop());
    port.onmessage = event => {
        const [id, value] = JSON.parse(event.data);
        if (id === 0) {
            if (value === "back") back(panel, request);
            else document.querySelector("#network").hidden = value === "online";
            return;
        }
        const entry = pending.get(id);
        if (!entry) return;
        pending.delete(id);
        if (value.error) entry.reject(new Error(value.error));
        else entry.resolve(value.result);
    };
    const styles = panel.styles.bind(panel), bind = panel.bind.bind(panel);
    const analyze = panel.runIndication.bind(panel);
    panel.runIndication = async form => {
        await analyze(form);
        requestAnimationFrame(() => {
            const modal = panel.shadowRoot.querySelector(".indication-modal");
            const result = modal?.querySelector('[role="alert"],.indication-results');
            if (!result) return;
            const head = modal.querySelector(".modal-head").offsetHeight;
            modal.scrollTop += result.getBoundingClientRect().top - modal.getBoundingClientRect().top - head - 12;
        });
    };
    panel.styles = () => styles()+theme;
    panel.bind = () => {bind(); decorate(panel,request);};
    document.querySelector("#startup").remove();
    document.querySelector("main").append(panel);
    panel.hass = {connected:true, language:navigator.language, config:{country},
        connection:{connected:true,sendMessagePromise:request}};
}
