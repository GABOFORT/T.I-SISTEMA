(function(){
  let panelAbierto = false;
  let ultimoConteo = null;
  let audioCtx = null;
  let nivelesConocidos = null;
  let recargaPendiente = false;

  function obtenerAudioCtx(){
    if(!audioCtx){
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      audioCtx = new AudioCtx();
    }
    if(audioCtx.state === 'suspended'){
      audioCtx.resume();
    }
    return audioCtx;
  }

  document.addEventListener('click', ()=>{ obtenerAudioCtx(); }, {once:true});
  document.addEventListener('keydown', ()=>{ obtenerAudioCtx(); }, {once:true});

  function sonarAlertaNotif(){
    try{
      const ctx = obtenerAudioCtx();
      [880, 1180].forEach((freq, i)=>{
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = 'sine';
        osc.frequency.value = freq;
        gain.gain.setValueAtTime(1, ctx.currentTime + i*0.18);
        gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + i*0.18 + 0.35);
        osc.connect(gain).connect(ctx.destination);
        osc.start(ctx.currentTime + i*0.18);
        osc.stop(ctx.currentTime + i*0.18 + 0.35);
      });
    }catch(e){}
  }

  function getCsrf(){
    const m = document.cookie.match(/csrftoken=([^;]+)/);
    return m ? m[1] : '';
  }

  function renderNotificaciones(lista){
    const cont = document.getElementById('notifList');
    if(!cont) return;
    if(!lista || lista.length === 0){
      cont.innerHTML = '<div class="notif-empty">Sin notificaciones</div>';
      return;
    }
    const escapar = window.esc || (v => String(v == null ? '' : v));
    cont.innerHTML = lista.map(n=>`
      <div class="notif-item ${n.leida ? '' : 'no-leida'}" data-noti="${escapar(n.id_notificacion)}">
        <div class="notif-item-msg">${escapar(n.mensaje)}</div>
        <div class="notif-item-fecha">${escapar(n.fecha)}</div>
      </div>
    `).join('');
    cont.querySelectorAll('.notif-item[data-noti]').forEach(function(el){
      el.addEventListener('click', function(){ marcarNotifLeida(el.dataset.noti, el); });
    });
  }

  async function cargarNotificaciones(soloConteo){
    try{
      // El sondeo solo necesita el numero del globo: pedir tambien los 30
      // mensajes en cada vuelta era mover datos que nadie iba a leer.
      const res = await fetch('/notificaciones/lista/' + (soloConteo ? '?conteo=1' : ''));
      if(!res.ok) return false;
      const data = await res.json();
      if(data.niveles){
        const firma = JSON.stringify(data.niveles);
        if(nivelesConocidos !== null && firma !== nivelesConocidos){
          // Cambiaron los permisos. Si hay un modal abierto se pospone la
          // recarga: recargar ahora borraria lo que se esta capturando.
          if(window.hayModalAbierto && window.hayModalAbierto()){
            recargaPendiente = true;
          } else {
            location.reload();
            return;
          }
        }
        nivelesConocidos = firma;
      }
      if(recargaPendiente && !(window.hayModalAbierto && window.hayModalAbierto())){
        location.reload();
        return;
      }
      const badge = document.getElementById('notifBadge');
      if(!badge) return false;
      if(data.no_leidas > 0){
        badge.textContent = data.no_leidas > 9 ? '9+' : data.no_leidas;
        badge.style.display = 'flex';
      } else {
        badge.style.display = 'none';
      }
      if(ultimoConteo !== null && data.no_leidas > ultimoConteo){
        sonarAlertaNotif();
      }
      const cambio = ultimoConteo !== data.no_leidas;
      ultimoConteo = data.no_leidas;
      if(!soloConteo){
        renderNotificaciones(data.notificaciones);
      }
      return cambio;
    }catch(e){}
    return false;
  }

  window.toggleNotifPanel = function(){
    panelAbierto = !panelAbierto;
    const panel = document.getElementById('notifPanel');
    if(!panel) return;
    panel.classList.toggle('open', panelAbierto);
    if(panelAbierto) cargarNotificaciones(false);
  };

  window.marcarNotifLeida = async function(id, el){
    if(el) el.classList.remove('no-leida');
    try{
      await fetch(`/notificaciones/leida/${id}/`, {method:'POST', headers:{'X-CSRFToken': getCsrf()}});
      cargarNotificaciones(true);
    }catch(e){}
  };

  window.marcarTodasLeidas = async function(){
    try{
      await fetch('/notificaciones/leidas-todas/', {method:'POST', headers:{'X-CSRFToken': getCsrf()}});
      cargarNotificaciones(false);
    }catch(e){}
  };

  document.addEventListener('click', e=>{
    const wrap = document.querySelector('.notif-bell-wrap');
    const panel = document.getElementById('notifPanel');
    if(wrap && panel && !wrap.contains(e.target)){
      panelAbierto = false;
      panel.classList.remove('open');
    }
  });

  document.addEventListener('DOMContentLoaded', ()=>{
    cargarNotificaciones(true);
    if(window.crearSondeo){
      // La campana es el unico sondeo que sigue con la pestana de fondo o con
      // un modal abierto: solo toca el globo y el sonido, nunca la pantalla que
      // se esta usando. Su techo es mas corto porque es el aviso que se espera
      // de inmediato, y la peticion reducida lo hace mas barato que antes.
      window.crearSondeo(()=>cargarNotificaciones(true), {
        max: 15000, enSegundoPlano: true, conModalAbierto: true
      });
    } else {
      setInterval(()=>cargarNotificaciones(true), 5000);
    }
  });
})();
