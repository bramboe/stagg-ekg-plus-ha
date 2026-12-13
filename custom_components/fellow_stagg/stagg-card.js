// A local Lovelace card. All commands go through the selected climate entity.
const labels = {
  en: ['Standby','Heating','Holding','No water','Unavailable','Target','Start heating','Turn off','Brew preset','Connection','Connected','Retrying','Stale','Disconnected','Not configured','Unknown','Check the kettle before retrying.','Hold setting','Estimated','Power control unavailable','Idle'],
  nl: ['Stand-by','Opwarmen','Warmhouden','Geen water','Niet beschikbaar','Doel','Opwarmen','Uitzetten','Zettemperatuur','Verbinding','Verbonden','Opnieuw verbinden','Verouderd','Verbroken','Niet ingesteld','Onbekend','Controleer de ketel voordat je het opnieuw probeert.','Warmhoudtijd','Nog ongeveer','Aan/uit niet beschikbaar','In rust']
};
const presets = {
  white_tea: ['White tea','Witte thee'], green_tea: ['Green tea','Groene thee'],
  oolong_tea: ['Oolong','Oolong'], pour_over_coffee: ['Pour-over','Filterkoffie'],
  french_press: ['French press','Cafetière'], black_tea: ['Black tea','Zwarte thee'], boil: ['Boil','Koken']
};
const links = ['connected','retrying','stale','disconnected','not_configured','unknown'];

class StaggCard extends HTMLElement {
  constructor() {
    super();
    const root = this.attachShadow({mode:'open'});
    root.innerHTML = `
      <style>
        :host{display:block;color:var(--primary-text-color);font-variant-numeric:tabular-nums}
        ha-card{display:block;padding:20px;border-radius:var(--ha-card-border-radius,18px);background:var(--ha-card-background,var(--card-background-color,#fff));--accent:var(--primary-color,#00796b)}
        ha-card[active]{--accent:#ad4219}
        header,section,footer{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
        header{font-weight:600;overflow-wrap:anywhere} #status{font-size:14px;color:var(--accent)}
        section{margin:18px 0 8px} strong{font-size:clamp(34px,10vw,50px);font-weight:500;letter-spacing:-1px}
        small,summary,#eta,details{font-size:14px;color:var(--secondary-text-color,#777)}
        progress{width:100%;height:8px;appearance:none;border:0;border-radius:6px;overflow:hidden;background:var(--divider-color,#eee)}
        progress::-webkit-progress-bar{background:var(--divider-color,#eee)}
        progress::-webkit-progress-value{background:var(--accent);border-radius:6px}
        progress::-moz-progress-bar{background:var(--accent)}
        #eta{margin-top:5px} footer{margin:18px 0 12px}
        select,button{box-sizing:border-box;font:inherit;min-height:44px;border-radius:12px;padding:8px 12px}
        label{position:relative;display:flex;flex:2 1 190px;min-width:0;max-width:100%}
        label::after{content:'';position:absolute;right:17px;top:50%;width:7px;height:7px;border:solid var(--accent);border-width:0 2px 2px 0;transform:translateY(-70%) rotate(45deg);pointer-events:none}
        label:has(:disabled)::after{opacity:.55}
        select{appearance:none;-webkit-appearance:none;width:100%;padding-right:42px;text-overflow:ellipsis;cursor:pointer;color:var(--primary-text-color);border:1px solid transparent;background:var(--secondary-background-color,#f1f1f1);transition:border-color .2s,background-color .2s,box-shadow .2s}
        select[data-set]{background:color-mix(in srgb,var(--accent) 12%,var(--card-background-color,#fff))}
        select:hover:not(:disabled){border-color:var(--accent)}
        select:focus-visible,button:focus-visible{outline:none;box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 30%,transparent)}
        option{background:var(--card-background-color,#fff);color:var(--primary-text-color)}
        button{flex:1 1 110px;background:var(--accent);color:var(--text-primary-color,#fff);border:none;cursor:pointer;transition:filter .2s}
        button:hover:not(:disabled){filter:brightness(1.08)}
        :disabled{opacity:.55;cursor:default}summary{cursor:pointer;padding:6px 0}
        #error{color:var(--error-color,#c43);overflow-wrap:anywhere}
        dl{display:grid;grid-template-columns:auto 1fr;gap:8px}dd{text-align:right;margin:0}
      </style>
      <ha-card>
        <header><span id="name"></span><span id="status" role="status"></span></header>
        <section><strong id="actual"></strong><small id="target"></small></section>
        <progress></progress><div id="eta"></div>
        <footer><label><select></select></label><button></button></footer>
        <div id="error" role="alert"></div>
        <details><summary></summary><dl><dt>Wi-Fi</dt><dd id="wifi"></dd><dt>Bluetooth</dt><dd id="ble"></dd>
        <dt>Firmware</dt><dd id="fw"></dd></dl></details>
      </ha-card>`;
    this.el = selector => root.querySelector(selector);
    this.el('button').onclick = () => this.send(this.on ? 'turn_off' : 'turn_on');
    this.el('select').onchange = e => this.send('set_preset_mode', {preset_mode:e.target.value});
  }
  static getStubConfig(hass) {
    return {entity:Object.keys(hass.states).find(k=>k.startsWith('climate.') && hass.states[k].attributes.stagg_presets_c)};
  }
  setConfig(config) {
    if (!/^climate\.\w+$/.test(config.entity)) throw Error('Select a Fellow Stagg climate entity');
    this.config = config;
    if (this.ha) this.render();
  }
  getCardSize() { return 5; }
  set hass(value) {
    const changed = !this.ha || this.ha.language !== value.language || this.ha.states[this.config?.entity] !== value.states[this.config?.entity];
    this.ha = value;
    if (this.config && changed) this.render();
  }
  async send(service, args={}) {
    if (this.busy || (service==='set_preset_mode' ? this.el('select') : this.el('button')).disabled) return;
    this.busy = true;
    this.el('#error').textContent = '';
    this.render();
    try {
      await this.ha.callService('climate',service,{entity_id:this.config.entity,...args});
    } catch (error) {
      this.el('#error').textContent = error?.message || this.t[16];
    } finally {
      this.busy = false;
      this.render();
    }
  }
  render() {
    const state = this.ha.states[this.config.entity];
    const a = state?.attributes || {};
    const nl = this.ha.language?.startsWith('nl');
    const t = this.t = nl ? labels.nl : labels.en;
    const set = (key,value) => {this.el(key).textContent = value;};
    const available = !!state && state.state !== 'unavailable' && !!a.stagg_presets_c;
    const on = this.on = state?.state === 'heat';
    const hold = on && a.stagg_hold;
    const unit = this.ha.config.unit_system.temperature;
    const format = v => Number.isFinite(v) ? v.toLocaleString(this.ha.language,{maximumFractionDigits:1})+' '+unit : '—';
    const current = a.current_temperature, target = a.temperature;
    const known = available && Number.isFinite(current) && Number.isFinite(target);
    const status = !available ? 4 : a.stagg_no_water ? 3 : !known || state.state==='unknown' ? 15 :
      hold ? 2 : !on ? 0 : a.hvac_action==='heating' ? 1 : 20;
    set('#name',this.config.name || a.friendly_name || 'Fellow Stagg');
    set('#status',t[status]);
    this.el('ha-card').toggleAttribute('active',on);
    set('#actual',available ? format(current) : '—');
    set('#target',t[5]+' · '+(available ? format(target) : '—'));
    const bar = this.el('progress');
    bar.setAttribute('aria-label',t[5]);
    bar.hidden = !known || !on;
    const zero = unit==='°F' ? 32 : 0;
    bar.max = Math.max(1,(target || 0)-zero);
    bar.value = hold ? bar.max : Math.max(0,(current || 0)-zero);
    const elapsed = a.stagg_hold_elapsed;
    if (hold && Number.isFinite(elapsed) && a.stagg_hold_minutes > 0) {
      bar.max = a.stagg_hold_minutes;
      bar.value = elapsed;
      bar.setAttribute('aria-label',t[17]);
    } else if (hold) {
      bar.hidden = true;
    }
    const eta = a.stagg_eta;
    set('#eta',status===2 && Number.isFinite(a.stagg_hold_minutes) ? t[17]+' · '+(Number.isFinite(elapsed) ? '≈ '+elapsed+' / ' : '')+a.stagg_hold_minutes+' min' :
      status===1 && Number.isFinite(eta) ? t[18]+' '+Math.floor(eta/60)+':'+String(eta%60).padStart(2,'0') : '');
    const select = this.el('select');
    const choices = Object.entries(a.stagg_presets_c || {}).filter(([key])=>Object.hasOwn(presets,key));
    const signature = JSON.stringify([choices,nl,unit]);
    if (this.signature !== signature) {
      this.signature = signature;
      select.replaceChildren(new Option(t[8],'none'),...choices.map(([key,c])=>
        new Option(presets[key][nl?1:0]+' · '+format(unit==='°F'?c*1.8+32:c),key)));
      select.setAttribute('aria-label',t[8]);
    }
    select.value = a.preset_mode || 'none';
    select.toggleAttribute('data-set',!!select.value && select.value!=='none');
    select.disabled = this.busy || !available || !a.stagg_settings;
    set('button',this.busy ? '…' : on ? t[7] : available && !a.stagg_power_control ? t[19] : t[6]);
    this.el('button').disabled = this.busy || !available || (!on && (!known || state.state!=='off' || a.stagg_lifted || a.stagg_no_water || !a.stagg_power_control));
    set('summary',t[9]+' · '+(available ? a.connection || t[15] : t[4]));
    const link = key => !available ? t[4] : links.includes(key) ? t[10+links.indexOf(key)] : t[15];
    set('#wifi',link(a.stagg_wifi));
    set('#ble',link(a.stagg_bluetooth));
    set('#fw',a.stagg_firmware || '—');
  }
}
if (!customElements.get('fellow-stagg-card')) {
  customElements.define('fellow-stagg-card',StaggCard);
  (window.customCards ||= []).push({type:'fellow-stagg-card',name:'Fellow Stagg EKG Pro',description:'Temperature, presets & connection',preview:true});
}
