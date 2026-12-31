export const DASHBOARD_HTML = `<!doctype html>
<html lang="id"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>QRIS Listener</title><style>
body{font-family:system-ui,sans-serif;max-width:920px;margin:32px auto;padding:0 18px;line-height:1.5;color:#172033}
section{border:1px solid #d8dee9;border-radius:14px;padding:18px;margin:16px 0}label{display:block;margin:10px 0 4px}
input,textarea,select,button{font:inherit;padding:10px;border:1px solid #aeb8c8;border-radius:8px;width:100%;box-sizing:border-box}
button{background:#14213d;color:white;cursor:pointer;margin-top:12px}pre{white-space:pre-wrap;word-break:break-word;background:#f4f6fa;padding:12px;border-radius:8px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:16px}.warn{background:#fff7e6}
</style></head><body>
<h1>QRIS Listener</h1>
<p>Server Cloudflare Workers + D1. Secret hanya ditampilkan sekali; simpan di tempat aman.</p>
<div class="grid">
<section><h2>Daftar merchant pertama</h2><label>Nama<input id="regName"></label><label>Email<input id="regEmail" type="email"></label>
<label>Kata sandi (min. 10)<input id="regPassword" type="password"></label><button onclick="register()">Daftar</button></section>
<section><h2>Masuk</h2><label>Email<input id="loginEmail" type="email"></label><label>Kata sandi<input id="loginPassword" type="password"></label>
<button onclick="login()">Masuk</button><button onclick="logout()">Keluar</button></section>
</div>
<section><h2>QRIS merchant</h2><label>Label<input id="qrisLabel" placeholder="BeresKonten"></label>
<label>Payload QRIS statis<textarea id="qrisPayload" rows="4"></textarea></label><button onclick="addQris()">Tambah QRIS</button>
<button onclick="loadAll()">Muat data</button></section>
<div class="grid">
<section><h2>Pairing HP</h2><p>Buat kode, lalu masukkan di aplikasi Android Listener.</p><button onclick="pairCode()">Buat kode pairing</button></section>
<section><h2>Webhook</h2><label>URL HTTPS<input id="webhookUrl" value="https://bereskonten.pages.dev/webhooks/qris-listener"></label>
<button onclick="addWebhook()">Buat webhook</button><p class="warn">Salin secret webhook sekali tampil ke secret Worker BeresKonten.</p></section>
</div>
<section><h2>Hasil</h2><pre id="out">Belum masuk.</pre></section>
<script>
let csrf='';
const out=document.getElementById('out');
const show=(v)=>out.textContent=typeof v==='string'?v:JSON.stringify(v,null,2);
async function api(path,method='GET',body){
 const r=await fetch(path,{method,headers:{'content-type':'application/json',...(csrf?{'x-csrf-token':csrf}:{})},body:body?JSON.stringify(body):undefined});
 const data=await r.json().catch(()=>({})); if(!r.ok) throw data; return data;
}
async function register(){try{const d=await api('/api/merchant/register','POST',{name:regName.value,email:regEmail.value,password:regPassword.value});csrf=d.csrf_token;show(d)}catch(e){show(e)}}
async function login(){try{const d=await api('/api/merchant/login','POST',{email:loginEmail.value,password:loginPassword.value});csrf=d.csrf_token;show(d);loadAll()}catch(e){show(e)}}
async function logout(){try{show(await api('/api/merchant/logout','POST',{}));csrf=''}catch(e){show(e)}}
async function addQris(){try{show(await api('/api/merchant/qris','POST',{label:qrisLabel.value,static_payload:qrisPayload.value}))}catch(e){show(e)}}
async function pairCode(){try{show(await api('/api/merchant/pair-code','POST',{}))}catch(e){show(e)}}
async function addWebhook(){try{show(await api('/api/merchant/webhooks','POST',{url:webhookUrl.value,events:['payment.paid','payment.unmatched']}))}catch(e){show(e)}}
async function loadAll(){try{show({me:await api('/api/merchant/me'),qris:await api('/api/merchant/qris'),devices:await api('/api/merchant/devices'),webhooks:await api('/api/merchant/webhooks'),invoices:await api('/api/merchant/invoices')})}catch(e){show(e)}}
</script></body></html>`;
