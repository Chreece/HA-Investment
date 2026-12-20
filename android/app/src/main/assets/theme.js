export default `
:host {line-height:1.4; font-variant-numeric:tabular-nums}
.page {padding:20px 16px 52px; max-width:1300px; margin:auto}
.topbar {align-items:center; gap:8px; margin-bottom:22px}
.topbar h1 {font-size:clamp(20px,5.8vw,28px); letter-spacing:-.03em; margin:0; overflow-wrap:anywhere}
.eyebrow,.free {display:none}
.header-actions {gap:4px; flex:none}
.header-actions .icon-btn {background:transparent; border:none; display:grid;place-items:center; min-width:42px; padding:0; height:44px}
.header-actions .active {color:var(--primary-color)}
button {touch-action:manipulation}
button:active {opacity:.72}
button:focus-visible,input:focus-visible,select:focus-visible {outline:2px solid #65e0b8;outline-offset:1px}
.hero {padding:14px; border:1px solid #305054; border-radius:22px; background:linear-gradient(112deg,#183b40,#172e3f 75%)}
.hero .hero-value {overflow-wrap:anywhere; letter-spacing:-.035em}
.hero .metric {min-width:0;overflow-wrap:anywhere}
.hero .metric strong {font-variant-numeric:tabular-nums}
.hero .hero-primary {padding:6px; min-width:0}
.hero .hero-primary .label {color:#b4d8d6;font-size:14px}
.hero:hover,.holding-card:hover,.category-card:hover {transform:none}
.page.start .hero {display:block; position:relative; overflow:hidden; padding:22px 16px; pointer-events:none}
.page.start .hero .metric,.page.start .hero-meta,.page.start .category-stack,.page.start .section-title {display:none}
.page.start .hero-primary {position:relative;z-index:1}
.page.start .hero-value {font-size:36px}
.hero-art {position:absolute;inset-inline-end:0;top:0;height:100%;width:48%;opacity:.9}
.device-card {display:flex;align-items:center;gap:14px;width:100%;text-align:start;padding:17px 15px;border:1px solid var(--divider-color);
    background:var(--card-background-color);border-radius:18px;margin:16px 0}
.device-card .glyph {flex:none;display:grid;place-items:center;border-radius:50%;background:#213e4c;height:44px;width:44px;color:#65e0b8}
.device-card small,.backup small,.phone-caption {display:block;color:var(--secondary-text-color);font-size:14px;line-height:1.5;margin-top:3px}
.device-card strong {font-size:17px;display:block}
.page:not(.start) .device-card {padding:10px 14px;gap:12px;border-radius:14px}
.page:not(.start) .device-card .glyph {width:32px;height:32px}
.page:not(.start) .device-card small {display:none}
.page:not(.start) .device-card strong {font-size:16px}
.device-card>svg {flex:none;margin-inline-start:auto}
.search-line {grid-template-columns:minmax(0,1fr) 90px;align-items:stretch;gap:8px}
.search-box {min-width:0;display:flex;align-items:center;border-radius:14px;background:var(--card-background-color);padding:0 11px;gap:9px}
.search-box svg {flex:none;color:var(--secondary-text-color)}
.search-box input {height:52px;min-width:0;font-size:15px;flex:auto;width:100%}
.search-currency span {position:absolute;clip-path:inset(100%);height:1px;width:1px}
.search-currency select {border-radius:14px;font-weight:650;font-size:15px;color:var(--primary-color)}
.search-wrap {margin:22px 0 14px}
.search-hint {font-size:13px;line-height:1.45;color:var(--secondary-text-color)}
.page.start .search-hint {display:none}
.phone-intro h2 {margin:26px 0 4px;letter-spacing:-.02em}
.phone-intro {max-width:570px}
.phone-intro + .search-wrap {margin-top:15px}
.phone-footer {display:flex;align-items:center;justify-content:center;gap:7px;font-size:13px;margin:26px auto 12px;color:var(--secondary-text-color)}
.phone-import {display:block;margin:10px auto;background:none;border:none;padding:10px;color:var(--primary-color);font-weight:600;font-size:14px}
.modal-backdrop {background:#020a11b0}
.modal-backdrop .modal {min-width:0;margin:0;max-height:100%;overflow:auto;overscroll-behavior:contain}
.modal-head {gap:12px}
.modal .setting-field,.modal .setting-check,.modal .transaction-field,.modal .disclaimer-ack,
.modal .indication-controls,.modal .indication-plan-controls,.modal .indication-advanced,
.modal .algorithm-explainer,.modal .indication-cost-confirm {font-size:14px}
.modal :is(.setting-field,.transaction-field,.indication-controls) :is(input,select) {font-size:16px}
.modal .setting-field>span,.modal .transaction-field>span,.modal .setting-check>span,
.modal .indication-plan-controls p,.modal .modal-head small,.modal .disclaimer-copy p {font-size:14px;line-height:1.45}
.modal .contribution-policy-note,.modal .holding-providers small,.modal .legal-settings small {font-size:13px;line-height:1.45}
.modal .setting-check input,.modal .disclaimer-ack input,.modal .indication-cost-confirm input {flex-shrink:0;min-width:19px;min-height:19px}
.modal .modal-head>div {min-width:0}
.modal .indication-results,.modal .indication-results * {min-width:0;overflow-wrap:anywhere}
.modal .indication-results {max-width:100%}
.modal .indication-results :is(p,small,span,.indication-method,.indication-warnings,.indication-meta,.indication-reasons),
.modal .candidate-source small,.modal .indication-results .allocation-explanation small {font-size:13px;line-height:1.45}
.hero-meta.missing-prices {font-size:14px;color:var(--warning-color);line-height:1.4}
.modal-head h3 {overflow-wrap:anywhere;margin:4px 0}
.modal-head button {flex:none; min-width:42px; min-height:42px}
.modal-actions {flex-wrap:wrap}
.modal .primary-btn,.modal .secondary-btn {min-height:44px;white-space:normal}
.settings-modal .setting-grid {margin:16px 0}
.backup {border-top:1px solid var(--divider-color);padding-top:16px;margin:18px 0}
.backup div {display:flex;flex-wrap:wrap;gap:10px;margin-top:12px}
.backup button {flex:auto}
@media(max-width:680px){
    .hero {grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
    .hero .hero-primary {grid-column:1/-1;grid-row:auto}
    .modal-backdrop {padding:10px 0 0;place-items:end center;grid-template-rows:minmax(0,1fr);grid-template-columns:minmax(0,1fr)}
    .modal-backdrop .modal {width:100%;border-radius:22px 22px 0 0;padding:16px 16px 24px;max-height:100%}
    .modal .modal-head {position:sticky;top:-16px;background:var(--card-background-color);z-index:8;padding:8px 0}
    .disclaimer-copy {font-size:14px}
    .setting-field,.setting-field input,.setting-field select {min-width:0;max-width:100%}
    .setting-field select {min-height:44px}
    .indication-modal .indication-controls,.indication-modal .indication-option-grid {grid-template-columns:minmax(0,1fr)}
}
@media(max-width:355px){
    .page {padding-inline:10px}
    .header-actions {gap:0}
    .header-actions .icon-btn {min-width:38px}
    .device-card {gap:10px;padding:13px 10px}
    .device-card .glyph {width:36px;height:36px}
}
`;
