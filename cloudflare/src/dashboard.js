const HEAD = `<!doctype html>
<html lang="id"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>QRIS Listener</title><style>
body{font-family:system-ui,sans-serif;max-width:920px;margin:32px auto;padding:0 18px;line-height:1.5;color:#172033}
section{border:1px solid #d8dee9;border-radius:14px;padding:18px;margin:16px 0}label{display:block;margin:10px 0 4px}
input,textarea,select,button{font:inherit;padding:10px;border:1px solid #aeb8c8;border-radius:8px;width:100%;box-sizing:border-box}
button{background:#14213d;color:white;cursor:pointer;margin-top:12px}
button:disabled{opacity:.55;cursor:not-allowed}
pre{white-space:pre-wrap;word-break:break-word;background:#f4f6fa;padding:12px;border-radius:8px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:16px}.warn{background:#fff7e6}[hidden]{display:none!important}
</style></head><body>
<h1>QRIS Listener</h1>
<p>Server Cloudflare Workers + D1. Secret hanya ditampilkan sekali; simpan di tempat aman.</p>`;

// Script bersama ditulis terpisah per halaman: halaman daftar/masuk tidak
// membawa fungsi panel merchant sama sekali.
const AUTH_SCRIPT = `<script>
const $=(id)=>document.getElementById(id);
const out=$('out');
const show=(v)=>{out.hidden=false;out.textContent=typeof v==='string'?v:JSON.stringify(v,null,2)};
const MESSAGES={
 registration_invalid:'Isi nama, email yang valid, dan kata sandi minimal 10 karakter.',
 registration_closed:'Pendaftaran merchant sudah ditutup. Silakan masuk dengan akun merchant yang ada.',
 setup_token_invalid:'Kode setup salah atau belum diisi. Isi kode setup dari pemilik server, lalu coba lagi.',
 email_registered:'Email ini sudah terdaftar. Silakan masuk.',
 login_invalid:'Email atau kata sandi salah, atau merchant belum terdaftar. Daftar dulu bila belum punya akun.',
 rate_limited:'Terlalu banyak percobaan. Tunggu sebentar lalu coba lagi.',
};
async function api(path,body){
 let r;
 try{r=await fetch(path,{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(body)})}
 catch{throw new Error('Tidak bisa menghubungi server. Periksa koneksi lalu coba lagi.')}
 const data=await r.json().catch(()=>({}));
 if(!r.ok)throw new Error(data.message&&data.message!==data.code?data.message:(MESSAGES[data.code]||'Permintaan gagal. Coba lagi.'));
 return data;
}
async function busy(button,label,fn){
 const original=button.textContent;
 button.disabled=true;button.textContent=label;
 try{await fn()}catch(e){show(e.message||String(e))}
 finally{button.disabled=false;button.textContent=original}
}
$('registerForm').addEventListener('submit',(event)=>{
 event.preventDefault();
 busy($('registerButton'),'Mendaftar…',async()=>{
  const setupToken=$('regSetupToken').value.trim();
  const d=await api('/api/merchant/register',{name:$('regName').value.trim(),email:$('regEmail').value.trim(),password:$('regPassword').value,...(setupToken?{setup_token:setupToken}:{})});
  show({pesan:'Merchant terdaftar. Simpan API key ini sekarang, hanya ditampilkan sekali.',merchant:d.merchant,api_key:d.api_key});
  const b=document.createElement('button');b.type='button';b.textContent='Sudah menyimpan API key — buka dashboard';
  b.addEventListener('click',()=>location.reload());document.body.appendChild(b);b.focus();
 });
});
$('loginForm').addEventListener('submit',(event)=>{
 event.preventDefault();
 busy($('loginButton'),'Masuk…',async()=>{
  await api('/api/merchant/login',{email:$('loginEmail').value.trim(),password:$('loginPassword').value});
  location.reload();
 });
});
</script></body></html>`;

const DASH_SCRIPT = `<script>
const $=(id)=>document.getElementById(id);
const out=$('out');
let csrf='';
const show=(v)=>{out.hidden=false;out.textContent=typeof v==='string'?v:JSON.stringify(v,null,2)};
const MESSAGES={
 login_required:'Sesi berakhir. Halaman dimuat ulang untuk masuk lagi.',
 csrf_invalid:'Token keamanan kedaluwarsa. Halaman dimuat ulang, lalu coba lagi.',
 qris_payload_invalid:'Payload QRIS statis tidak valid. Salin payload lengkap dari QRIS merchant, bukan nama atau NMID saja.',
 webhook_url_invalid:'URL webhook harus HTTPS publik yang valid.',
 webhook_limit:'Batas 5 webhook tercapai.',
 rate_limited:'Terlalu banyak percobaan. Tunggu sebentar lalu coba lagi.',
};
async function api(path,method='GET',body){
 let r;
 try{r=await fetch(path,{method,headers:{'content-type':'application/json',...(csrf?{'x-csrf-token':csrf}:{})},body:body?JSON.stringify(body):undefined})}
 catch{throw new Error('Tidak bisa menghubungi server. Periksa koneksi lalu coba lagi.')}
 const data=await r.json().catch(()=>({}));
 if(!r.ok){
  if(data.code==='login_required'||data.code==='csrf_invalid'){show(MESSAGES[data.code]);setTimeout(()=>location.reload(),800)}
  throw new Error(data.message&&data.message!==data.code?data.message:(MESSAGES[data.code]||'Permintaan gagal. Coba lagi.'));
 }
 return data;
}
const actionButtons=()=>[...document.querySelectorAll('#protected button')];
function setReady(ready){for(const b of actionButtons())b.disabled=!ready}
async function busy(button,label,fn){
 const original=button.textContent;
 setReady(false);button.textContent=label;
 try{await fn()}catch(e){show(e.message||String(e))}
 finally{button.textContent=original;setReady(true)}
}
async function loadAll(){
 const sections=[['me','/api/merchant/me'],['qris','/api/merchant/qris'],['devices','/api/merchant/devices'],['webhooks','/api/merchant/webhooks'],['invoices','/api/merchant/invoices']];
 const results=await Promise.allSettled(sections.map((section)=>api(section[1])));
 const data={};const errors={};
 results.forEach((r,i)=>{const name=sections[i][0];if(r.status==='fulfilled')data[name]=r.value;else errors[name]=r.reason&&r.reason.message?r.reason.message:String(r.reason)});
 if(Object.keys(errors).length)data.gagal_dimuat=errors;
 show(data);
}
$('qrisForm').addEventListener('submit',(event)=>{
 event.preventDefault();
 busy($('addQrisButton'),'Menambah QRIS…',async()=>{
  const label=$('qrisLabel').value.trim(),payload=$('qrisPayload').value.trim();
  if(!label||!payload)throw new Error('Isi label dan payload QRIS statis dulu.');
  const d=await api('/api/merchant/qris','POST',{label,static_payload:payload});
  show({pesan:'QRIS merchant ditambahkan.',qris:d.qris});
  $('qrisPayload').value='';
 });
});
$('loadButton').addEventListener('click',()=>busy($('loadButton'),'Memuat data…',loadAll));
$('pairButton').addEventListener('click',()=>busy($('pairButton'),'Membuat kode…',async()=>{
 const d=await api('/api/merchant/pair-code','POST',{});
 show({pesan:'Masukkan kode ini di aplikasi Android Listener sebelum kedaluwarsa.',code:d.code,expires_at:d.expires_at});
}));
$('webhookForm').addEventListener('submit',(event)=>{
 event.preventDefault();
 busy($('webhookButton'),'Membuat webhook…',async()=>{
  const url=$('webhookUrl').value.trim();
  if(!url)throw new Error('Isi URL webhook dulu.');
  const d=await api('/api/merchant/webhooks','POST',{url,events:['payment.paid','payment.expired','payment.cancelled','payment.unmatched','device.online','device.offline']});
  show({pesan:'Webhook dibuat. Salin secret ini sekarang ke secret Worker BeresKonten, hanya ditampilkan sekali.',webhook:d.webhook,secret:d.secret});
 });
});
$('logoutButton').addEventListener('click',()=>busy($('logoutButton'),'Keluar…',async()=>{
 await api('/api/merchant/logout','POST',{});
 location.reload();
}));
async function initDashboard(){
 setReady(false);
 try{
  const d=await api('/api/merchant/session/csrf','POST',{});
  csrf=d.csrf_token;
  await loadAll();
 }catch(e){show(e.message||String(e))}
 finally{if(csrf)setReady(true)}
}
initDashboard();
</script></body></html>`;

// Tanpa login: hanya daftar + masuk. Panel QRIS, pairing, dan webhook
// tidak dikirim sama sekali ke browser; backend juga menolaknya dengan
// 401 login_required.
export const AUTH_HTML = `${HEAD}
<div class="grid">
<section><h2>Daftar merchant pertama</h2>
<form id="registerForm">
<label for="regName">Nama</label><input id="regName" autocomplete="name" required>
<label for="regEmail">Email</label><input id="regEmail" type="email" autocomplete="email" required>
<label for="regPassword">Kata sandi (min. 10)</label><input id="regPassword" type="password" autocomplete="new-password" minlength="10" required>
<label for="regSetupToken">Kode setup (hanya bila diminta pemilik server)</label><input id="regSetupToken" type="password" autocomplete="off">
<button id="registerButton" type="submit">Daftar</button>
</form></section>
<section><h2>Masuk</h2>
<form id="loginForm">
<label for="loginEmail">Email</label><input id="loginEmail" type="email" autocomplete="email" required>
<label for="loginPassword">Kata sandi</label><input id="loginPassword" type="password" autocomplete="current-password" required>
<button id="loginButton" type="submit">Masuk</button>
</form></section>
</div>
<pre id="out" hidden></pre>
${AUTH_SCRIPT}`;

// Sudah login: panel merchant saja, tanpa form daftar/masuk. Semua tombol
// mulai nonaktif sampai sesi dan token CSRF terverifikasi.
export const DASHBOARD_HTML = `${HEAD}
<div id="protected">
<section><h2>QRIS merchant</h2>
<form id="qrisForm">
<label for="qrisLabel">Label</label><input id="qrisLabel" placeholder="BeresKonten" required>
<label for="qrisPayload">Payload QRIS statis</label><textarea id="qrisPayload" rows="4" required></textarea>
<button id="addQrisButton" type="submit" disabled>Tambah QRIS</button>
</form>
<button id="loadButton" type="button" disabled>Muat data</button></section>
<div class="grid">
<section><h2>Pairing HP</h2><p>Buat kode, lalu masukkan di aplikasi Android Listener.</p>
<button id="pairButton" type="button" disabled>Buat kode pairing</button></section>
<section><h2>Webhook</h2>
<form id="webhookForm">
<label for="webhookUrl">URL HTTPS</label><input id="webhookUrl" type="url" value="https://bereskonten.pages.dev/webhooks/qris-listener" required>
<button id="webhookButton" type="submit" disabled>Buat webhook</button>
</form>
<p class="warn">Salin secret webhook sekali tampil ke secret Worker BeresKonten.</p></section>
</div>
<section><h2>Hasil</h2><pre id="out">Memuat…</pre>
<button id="logoutButton" type="button" disabled>Keluar</button></section>
</div>
${DASH_SCRIPT}`;
