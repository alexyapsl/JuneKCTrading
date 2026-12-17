#!/usr/bin/env python3
"""
Live KC chart server
====================

Serves a single-page chart that auto-refreshes with the latest 3-min bars,
Keltner Channel lines, and signal markers from the experiment JSONL logs.

Signal inspector: click any signal marker (or its row in the side panel) to
draw that signal's entry/SL/TP lines; click empty chart space to deselect.
Exit markers + realized pts come from IG DEAL transactions (/api/trades).

Usage:
    py scripts/live_chart_server.py [--port 8787]

Endpoints:
    /                     -> chart page (HTML)
    /api/experiments      -> list of experiments (id, name, active)
    /api/bars?exp=<id>&since=<iso>&limit=<n>  -> bars JSON
    /api/position?exp=<id> -> live broker position + working orders + price
    /api/trades?exp=<id>   -> closed DEAL transactions (entry/exit/pnl)
"""

import argparse
import glob
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
EXP_DIR = ROOT / "logs" / "experiments"
EPIC = "IX.D.DOW.IFS.IP"

PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>KC Live Chart</title>
<script src="https://unpkg.com/lightweight-charts@4.2.0/dist/lightweight-charts.standalone.production.js"></script>
<style>
  :root { color-scheme: dark; }
  body { margin:0; background:#0d1117; color:#e6edf3; font:13px/1.4 -apple-system,Segoe UI,Roboto,sans-serif; }
  #bar { display:flex; gap:10px; align-items:center; padding:8px 12px; background:#161b22; border-bottom:1px solid #30363d; flex-wrap:wrap; }
  select,button { background:#21262d; color:#e6edf3; border:1px solid #30363d; border-radius:6px; padding:4px 8px; }
  #status { margin-left:auto; color:#8b949e; }
  #status.live { color:#3fb950; }
  #status.stale { color:#d29922; }
  @keyframes pulse { 0% { background:#1f6feb; } 100% { background:transparent; } }
  #status.flash { animation: pulse 1.2s ease-out; }
  #main { display:flex; }
  #wrap { flex:1; min-width:0; position:relative; }
  #chart { width:100%; height:calc(100vh - 96px); }
  #legend { padding:6px 12px; color:#8b949e; background:#161b22; border-bottom:1px solid #30363d; white-space:nowrap; overflow-x:auto; }
  .dot { display:inline-block; width:9px; height:9px; border-radius:50%; margin:0 4px 0 10px; vertical-align:middle; }
  #panel { width:238px; flex:0 0 238px; background:#0d1117; border-left:1px solid #30363d; height:calc(100vh - 41px); overflow-y:auto; }
  .ph { padding:6px 10px; color:#8b949e; background:#161b22; border-bottom:1px solid #30363d; position:sticky; top:0; font-weight:600; }
  .row { padding:5px 10px; border-bottom:1px solid #161b22; cursor:pointer; display:flex; gap:6px; align-items:baseline; }
  .row:hover { background:#161b22; }
  .row.sel { background:#1f2a3d; border-left:3px solid #58a6ff; padding-left:7px; }
  .row .t { color:#8b949e; font-size:12px; }
  .row .dL { color:#3fb950; font-weight:700; }
  .row .dS { color:#f85149; font-weight:700; }
  .row .st { margin-left:auto; font-size:12px; }
  .row .pnl-pos { color:#3fb950; }
  .row .pnl-neg { color:#f85149; }
  .row .mut { color:#8b949e; }
  #chip { position:absolute; top:8px; left:8px; z-index:10; background:rgba(22,27,34,.95); border:1px solid #30363d; border-radius:8px; padding:8px 30px 8px 12px; font-size:12px; line-height:1.55; display:none; max-width:300px; }
  #chipx { position:absolute; top:4px; right:9px; cursor:pointer; color:#8b949e; font-size:14px; }
  #chipx:hover { color:#e6edf3; }
  #chip b.pos { color:#3fb950; } #chip b.neg { color:#f85149; }
</style>
</head>
<body>
<div id="bar">
  <b>KC Live</b>
  <select id="exp"></select>
  <select id="range">
    <option value="6">last 6h</option>
    <option value="12" selected>last 12h</option>
    <option value="24">last 24h</option>
    <option value="72">last 3d</option>
    <option value="0">all week</option>
  </select>
  <label><input type="checkbox" id="follow" checked> follow</label>
  <span id="status">connecting…</span>
</div>
<div id="main">
  <div id="wrap">
    <div id="legend"></div>
    <div id="chart"></div>
    <div id="chip"><span id="chipx">✕</span><div id="chipbody"></div></div>
  </div>
  <div id="panel">
    <div class="ph">signals</div>
    <div id="plist"></div>
    <div class="ph">pending orders</div>
    <div id="olist"></div>
  </div>
</div>
<script>
const HKT_OFFSET_MS = 8*3600*1000;
let chart, candleSeries, midSeries, upperSeries, lowerSeries, segSeries;
let lastTs = 0;            // unix seconds of last bar seen
let curExp = null;
let pollTimer = null;
let signals = [];          // signal markers info
let priceLines = [];       // inspected/default signal lines (initial entry/SL/TP)
let brokerLines = [];      // live broker lines (position entry, trailed SL/TP)
let orderLines = [];       // pending working-order lines
let livePriceLine = null;  // live bid/offer mid
let brokerState = null;    // last /api/position response
let trades = [];           // closed deals from /api/trades
let selectedSigId = null;  // inspected signal_id (null = default: last accepted)

function toSec(iso){ return Math.floor(new Date(iso).getTime()/1000); }
function hktLabel(sec){ return new Date(sec*1000).toLocaleString('en-GB',{timeZone:'Asia/Hong_Kong',hour12:false}); }
function hktShort(sec){ return new Date(sec*1000).toLocaleString('en-GB',{timeZone:'Asia/Hong_Kong',hour12:false,month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'}); }

async function api(path){
  const r = await fetch(path);
  if(!r.ok) throw new Error(await r.text());
  return r.json();
}

async function loadExperiments(){
  const list = await api('/api/experiments');
  const sel = document.getElementById('exp');
  sel.innerHTML = '';
  for(const e of list){
    const o = document.createElement('option');
    o.value = e.id;
    o.textContent = `${e.id} — ${e.name}${e.active?'':' (stale)'}`;
    sel.appendChild(o);
  }
  if(list.length){
    curExp = list[0].id;
    sel.value = curExp;
  }
}

function buildChart(){
  const el = document.getElementById('chart');
  el.innerHTML = '';
  chart = LightweightCharts.createChart(el, {
    layout: { background:{color:'#0d1117'}, textColor:'#c9d1d9' },
    grid: { vertLines:{color:'#21262d'}, horzLines:{color:'#21262d'} },
    timeScale: { timeVisible:true, secondsVisible:false, borderColor:'#30363d' },
    rightPriceScale: { borderColor:'#30363d' },
    crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
  });
  candleSeries = chart.addCandlestickSeries({
    upColor:'#26a69a', downColor:'#ef5350', wickUpColor:'#26a69a', wickDownColor:'#ef5350', borderVisible:false,
  });
  midSeries   = chart.addLineSeries({ color:'#f0b90b', lineWidth:1, priceLineVisible:false, lastValueVisible:false, crosshairMarkerVisible:false });
  upperSeries = chart.addLineSeries({ color:'#58a6ff', lineWidth:1, priceLineVisible:false, lastValueVisible:false, crosshairMarkerVisible:false });
  lowerSeries = chart.addLineSeries({ color:'#58a6ff', lineWidth:1, priceLineVisible:false, lastValueVisible:false, crosshairMarkerVisible:false });
  segSeries   = chart.addLineSeries({ color:'#8b949e', lineWidth:2, priceLineVisible:false, lastValueVisible:false, crosshairMarkerVisible:false });
  chart.subscribeClick(onChartClick);
  window.addEventListener('resize', ()=> chart.applyOptions({width: el.clientWidth, height: el.clientHeight}));
}

function onChartClick(param){
  if(!param.time){ selectSignal(null); return; }
  const t = Number(param.time);
  let best=null, bd=1e9;
  for(const s of signals){
    const d = Math.abs(toSec(s.timestamp_utc)-t);
    if(d<bd){ bd=d; best=s; }
  }
  if(best && bd<=420) selectSignal(best.signal.signal_id);
  else selectSignal(null);
}

function findSignal(id){ return signals.find(s=>s.signal.signal_id===id) || null; }

function selectSignal(id){
  selectedSigId = id;
  renderSignalLevels();
  renderChip();
  renderPanel();
}

function clearPriceLines(){
  for(const pl of priceLines){ try{ candleSeries.removePriceLine(pl); }catch(e){} }
  priceLines = [];
}
function clearBrokerLines(){
  for(const pl of brokerLines){ try{ candleSeries.removePriceLine(pl); }catch(e){} }
  brokerLines = [];
  for(const pl of orderLines){ try{ candleSeries.removePriceLine(pl); }catch(e){} }
  orderLines = [];
  if(livePriceLine){ try{ candleSeries.removePriceLine(livePriceLine); }catch(e){} livePriceLine = null; }
}

function renderBrokerLevels(){
  clearBrokerLines();
  if(!brokerState || !brokerState.ok) return;
  const mk = (price, color, title, style)=> brokerLines.push(candleSeries.createPriceLine({price, color, lineWidth:2, lineStyle:style, axisLabelVisible:true, title}));
  const p = brokerState.position;
  if(p){
    const dir = p.direction==='BUY' ? 'LONG' : 'SHORT';
    mk(p.level, '#3fb950', `pos ${dir}`, LightweightCharts.LineStyle.Solid);
    if(brokerState.sl) mk(brokerState.sl, '#f85149', 'SL live', LightweightCharts.LineStyle.Dashed);
    if(brokerState.tp) mk(brokerState.tp, '#58a6ff', 'TP live', LightweightCharts.LineStyle.Dashed);
  }
  // pending entry working orders (distinct dotted purple)
  for(const o of (brokerState.orders||[])){
    if(o.level==null) continue;
    if(p && o.direction!==p.direction) continue;  // opposite-dir orders are the position's exits
    orderLines.push(candleSeries.createPriceLine({price:o.level, color:'#bc8cff', lineWidth:1,
      lineStyle:LightweightCharts.LineStyle.SparseDotted, axisLabelVisible:true,
      title:`pend ${o.direction==='BUY'?'L':'S'}`}));
  }
  if(brokerState.bid && brokerState.offer){
    const mid = (brokerState.bid + brokerState.offer) / 2;
    livePriceLine = candleSeries.createPriceLine({price: mid, color:'#e3b341', lineWidth:1, lineStyle:LightweightCharts.LineStyle.Dotted, axisLabelVisible:true, title:''});
  }
}

async function pollPosition(){
  if(!curExp) return;
  try{
    const d = await api(`/api/position?exp=${curExp}`);
    brokerState = d;
    renderBrokerLevels();
    renderLegend();
    renderPanel();
  }catch(e){ /* keep last known state */ }
}

function tradeLevels(s){
  // derive entry/SL/TP absolute levels from a signal record (any status).
  // dynamic-mgmt experiments: these are the INITIAL placed levels (per Alex, fine).
  const dir = s.signal.direction;
  const resp = (s.execution && s.execution.response) || {};
  const entry = resp.level || s.signal.entry_price;
  let sl = s.signal.stop_loss || null;
  let tp = null;
  if(resp.stopDistance!=null) sl = dir==='LONG' ? entry - resp.stopDistance : entry + resp.stopDistance;
  if(resp.limitDistance!=null) tp = dir==='LONG' ? entry + resp.limitDistance : entry - resp.limitDistance;
  if(tp==null && s.kc){ tp = dir==='LONG' ? s.kc.upper : s.kc.lower; }  // band target at signal time
  return {dir, entry, sl, tp};
}

function barTs(t){ return Math.round(Number(t)/180)*180; }  // snap to 3-min bar grid

function matchTradeForSignal(s){
  // a trade belongs to a signal only if it opened AFTER the signal time
  // (tiny -30s tolerance for clock skew). Prefer the earliest fill after the
  // signal; fall back to the closest skewed match only if none qualifies.
  const dir = s.signal.direction;
  const st = toSec(s.timestamp_utc);
  const entry = tradeLevels(s).entry;
  let bestAfter=null, dAfter=Infinity, bestSkew=null, dSkew=Infinity;
  for(const tr of trades){
    const tdir = tr.direction==='BUY' ? 'LONG' : 'SHORT';
    if(tdir!==dir || tr.open_ts==null) continue;
    if(entry!=null && tr.open_level!=null && Math.abs(tr.open_level-entry) > 40) continue;
    const d = tr.open_ts - st;
    if(d >= 0 && d <= 1500 && d < dAfter){ dAfter=d; bestAfter=tr; }
    else if(d >= -30 && d < 0 && -d < dSkew){ dSkew=-d; bestSkew=tr; }
  }
  return bestAfter || bestSkew;
}

function renderSignalLevels(){
  clearPriceLines();
  segSeries.setData([]);
  let target = null, bright = false;
  if(selectedSigId){
    target = findSignal(selectedSigId);
    bright = true;
  }
  if(!target){
    const acc = signals.filter(s=>s.execution && s.execution.status==='ACCEPTED');
    if(acc.length) target = acc[acc.length-1];
    bright = false;
  }
  if(!target) return;
  const L = tradeLevels(target);
  const w = bright ? 2 : 1;
  const mk = (price, color, title, style)=> priceLines.push(candleSeries.createPriceLine({price, color, lineWidth:w, lineStyle:style, axisLabelVisible:true, title}));
  mk(L.entry, '#3fb950', (bright?'sel ':'')+'entry '+L.dir, LightweightCharts.LineStyle.Solid);
  if(L.sl) mk(L.sl, '#f85149', 'SL', LightweightCharts.LineStyle.Dashed);
  if(L.tp) mk(L.tp, '#58a6ff', 'TP', LightweightCharts.LineStyle.Dashed);
  // entry->exit segment for the matched closed trade
  const tr = matchTradeForSignal(target);
  if(tr && tr.open_ts && tr.close_ts && tr.open_level!=null && tr.close_level!=null){
    const pts = tr.direction==='BUY' ? tr.close_level - tr.open_level : tr.open_level - tr.close_level;
    segSeries.applyOptions({color: pts>=0 ? '#3fb950' : '#f85149'});
    segSeries.setData([{time:barTs(tr.open_ts), value:tr.open_level},{time:barTs(tr.close_ts), value:tr.close_level}]);
  }
}

function statusInfo(s){
  const ex = s.execution || {};
  const st = ex.status || 'SIGNAL';
  if(st==='ACCEPTED') return {cls:'', txt:'✓', label:'accepted'};
  if(st==='IGNORED_RR') return {cls:'mut', txt:'rr '+(ex.rr!=null?ex.rr:''), label:'RR-filtered (rr='+(ex.rr!=null?ex.rr:'?')+')'};
  return {cls:'mut', txt:'✕', label:st.toLowerCase()+(ex.reason?': '+ex.reason:'')};
}

function renderChip(){
  const chip = document.getElementById('chip');
  if(!selectedSigId){ chip.style.display='none'; return; }
  const s = findSignal(selectedSigId);
  if(!s){ chip.style.display='none'; return; }
  const L = tradeLevels(s);
  const si = statusInfo(s);
  const tr = matchTradeForSignal(s);
  let html = `<b style="color:${L.dir==='LONG'?'#3fb950':'#f85149'}">${L.dir}</b> ` +
             `${hktLabel(toSec(s.timestamp_utc))} HKT<br>` +
             `entry <b>${fmt1(L.entry)}</b>` +
             (L.sl!=null?` · SL <b>${fmt1(L.sl)}</b>`:'') +
             (L.tp!=null?` · TP <b>${fmt1(L.tp)}</b>`:'') + `<br>` +
             `<span style="color:#8b949e">${si.label}</span>`;
  if(tr){
    const pts = tr.direction==='BUY' ? tr.close_level - tr.open_level : tr.open_level - tr.close_level;
    const cash = (tr.pnl===null || tr.pnl===undefined) ? null : Number(tr.pnl);
    html += `<br>exit <b>${fmt1(tr.close_level)}</b> ${hktShort(tr.close_ts)} HKT` +
            ` · <b class="${pts>=0?'pos':'neg'}">${pts>=0?'+':''}${pts.toFixed(1)} pts</b>` +
            (cash!=null ? ` · P&L <b class="${cash>=0?'pos':'neg'}">£${cash>=0?'+':''}${cash.toFixed(2)}</b>` : '');
  } else if(s.execution && s.execution.status==='ACCEPTED'){
    html += `<br><span style="color:#8b949e">no closed DEAL matched yet (still open, outside lookback, or trades not loaded)</span>`;
  }
  document.getElementById('chipbody').innerHTML = html;
  chip.style.display = 'block';
}

function fmt1(v){ return v==null?'?':Number(v).toFixed(1); }

function renderPanel(){
  const el = document.getElementById('plist');
  const rows = [];
  const sorted = [...signals].sort((a,b)=>toSec(b.timestamp_utc)-toSec(a.timestamp_utc));
  for(const s of sorted){
    const dir = s.signal.direction;
    const si = statusInfo(s);
    const tr = matchTradeForSignal(s);
    let pnl = '';
    if(tr && tr.open_level!=null && tr.close_level!=null){
      const pts = tr.direction==='BUY' ? tr.close_level - tr.open_level : tr.open_level - tr.close_level;
      pnl = `<span class="${pts>=0?'pnl-pos':'pnl-neg'}">${pts>=0?'+':''}${pts.toFixed(1)}</span>`;
    }
    rows.push(`<div class="row${s.signal.signal_id===selectedSigId?' sel':''}" data-sid="${s.signal.signal_id}">` +
      `<span class="t">${hktShort(toSec(s.timestamp_utc))}</span>` +
      `<span class="d${dir==='LONG'?'L':'S'}">${dir==='LONG'?'L':'S'}</span>` +
      `<span class="st">${pnl} <span class="${si.cls}">${si.txt}</span></span></div>`);
  }
  el.innerHTML = rows.join('') || '<div class="row mut">none in range</div>';
  for(const r of el.querySelectorAll('.row[data-sid]')){
    r.addEventListener('click', ()=> selectSignal(r.dataset.sid===selectedSigId ? null : r.dataset.sid));
  }
  // pending orders
  const ol = document.getElementById('olist');
  const ords = (brokerState && brokerState.ok && brokerState.orders) || [];
  const p = brokerState && brokerState.ok ? brokerState.position : null;
  const pend = ords.filter(o=> o.level!=null && (!p || o.direction===p.direction));
  ol.innerHTML = pend.length ? pend.map(o=>
    `<div class="row"><span class="d${o.direction==='BUY'?'L':'S'}">${o.direction==='BUY'?'L':'S'}</span>` +
    `<span>@ ${fmt1(o.level)}</span>` +
    `<span class="st mut">${o.stop_distance!=null?'SLd '+o.stop_distance:''} ${o.limit_distance!=null?'TPd '+o.limit_distance:''}</span></div>`
  ).join('') : '<div class="row mut">none</div>';
}

function renderMarkers(){
  const markers = [];
  for(const s of signals){
    const t = toSec(s.timestamp_utc);
    const dir = s.signal.direction;
    const st = s.execution ? s.execution.status : 'SIGNAL';
    let color, text;
    if(st==='ACCEPTED'){ color = dir==='LONG' ? '#3fb950' : '#f85149'; text = dir==='LONG'?'L':'S'; }
    else { color = '#8b949e'; text = dir==='LONG'?'l':'s'; }  // ignored/rejected
    if(s.signal.signal_id===selectedSigId){ text = '▶'+text; }
    markers.push({
      time: t,
      position: dir==='LONG' ? 'belowBar' : 'aboveBar',
      color, text,
      shape: dir==='LONG' ? 'arrowUp' : 'arrowDown',
    });
  }
  for(const tr of trades){
    if(tr.close_ts==null || tr.open_level==null || tr.close_level==null) continue;
    const pts = tr.direction==='BUY' ? tr.close_level - tr.open_level : tr.open_level - tr.close_level;
    markers.push({
      time: barTs(tr.close_ts),
      position: tr.direction==='BUY' ? 'aboveBar' : 'belowBar',
      color: pts>=0 ? '#3fb950' : '#f85149',
      text: `${pts>=0?'+':''}${pts.toFixed(0)}`,
      shape: 'square',
      size: 0,
    });
  }
  markers.sort((a,b)=>a.time-b.time);
  candleSeries.setMarkers(markers);
}

function renderLegend(){
  const acc = signals.filter(s=>s.execution && s.execution.status==='ACCEPTED');
  const ign = signals.length - acc.length;
  let html = `<span class="dot" style="background:#f0b90b"></span>KC mid
              <span class="dot" style="background:#58a6ff"></span>KC upper/lower
              <span class="dot" style="background:#bc8cff"></span>pending order
              <span style="margin-left:14px">${signals.length} signals (${acc.length} accepted, ${ign} filtered) · click a signal to inspect</span>`;
  if(acc.length){
    const s = acc[acc.length-1];
    const L = tradeLevels(s);
    html += `<span style="margin-left:14px">last trade: <b>${L.dir}</b> @ ${L.entry}` +
            (L.sl?` SL ${L.sl.toFixed(1)}`:'') +
            (L.tp?` TP ${L.tp.toFixed(1)}`:'') +
            ` (${hktLabel(toSec(s.timestamp_utc))} HKT)</span>`;
  }
  if(brokerState){
    if(brokerState.ok && brokerState.position){
      const p = brokerState.position;
      const dir = p.direction==='BUY'?'LONG':'SHORT';
      html += `<span style="margin-left:14px;color:#3fb950">OPEN ${dir} ${p.size} @ ${p.level}` +
              (brokerState.sl?` · SL ${brokerState.sl}`:'') +
              (brokerState.tp?` · TP ${brokerState.tp}`:'') +
              ` (live)</span>`;
    } else if(brokerState.ok){
      html += `<span style="margin-left:14px;color:#8b949e">no open position</span>`;
    } else {
      html += `<span style="margin-left:14px;color:#d29922">broker: ${brokerState.error||'error'}</span>`;
    }
  }
  document.getElementById('legend').innerHTML = html;
}

async function fullLoad(){
  const hours = document.getElementById('range').value;
  const data = await api(`/api/bars?exp=${curExp}&hours=${hours}`);
  lastTs = 0;
  signals = data.signals || [];
  brokerState = null;
  selectedSigId = null;
  trades = [];
  clearBrokerLines();
  const candles=[], mid=[], up=[], lo=[];
  for(const b of data.bars){
    const t = toSec(b.timestamp_utc);
    candles.push({time:t, open:b.open, high:b.high, low:b.low, close:b.close});
    if(b.kc){ mid.push({time:t,value:b.kc.mid}); up.push({time:t,value:b.kc.upper}); lo.push({time:t,value:b.kc.lower}); }
    if(t>lastTs) lastTs=t;
  }
  candleSeries.setData(candles);
  midSeries.setData(mid); upperSeries.setData(up); lowerSeries.setData(lo);
  segSeries.setData([]);
  renderMarkers(); renderSignalLevels(); renderLegend(); renderChip(); renderPanel();
  chart.timeScale().fitContent();
  updateStatus();
  fetchTrades();
}

async function fetchTrades(){
  if(!curExp) return;
  try{
    const d = await api(`/api/trades?exp=${curExp}`);
    if(d.ok){ trades = d.trades.map(t=>({...t, open_ts:t.open_ts?Math.floor(t.open_ts):null, close_ts:t.close_ts?Math.floor(t.close_ts):null})); }
    renderMarkers(); renderChip(); renderPanel();
    if(selectedSigId) renderSignalLevels();
  }catch(e){ /* outcomes are best-effort */ }
}

async function poll(){
  try{
    const data = await api(`/api/bars?exp=${curExp}&since_ts=${lastTs}`);
    if(data.bars.length){
      flashStatus();
      for(const b of data.bars){
        const t = toSec(b.timestamp_utc);
        candleSeries.update({time:t, open:b.open, high:b.high, low:b.low, close:b.close});
        if(b.kc){ midSeries.update({time:t,value:b.kc.mid}); upperSeries.update({time:t,value:b.kc.upper}); lowerSeries.update({time:t,value:b.kc.lower}); }
        if(t>lastTs) lastTs=t;
      }
      if(data.signals && data.signals.length){
        const known = new Set(signals.map(s=>s.signal.signal_id));
        for(const s of data.signals){ if(!known.has(s.signal.signal_id)) signals.push(s); }
        renderMarkers(); renderSignalLevels(); renderLegend(); renderChip(); renderPanel();
      }
      if(document.getElementById('follow').checked) chart.timeScale().scrollToRealTime();
    }
    updateStatus();
  }catch(e){
    setStatus('error: '+e.message+' (retrying)', 'stale');
  }
}

function setStatus(msg, cls){
  const el = document.getElementById('status');
  el.textContent = msg; el.className = cls||'';
}
function fmtClock(sec){ return new Date(sec*1000).toLocaleTimeString('en-GB',{timeZone:'Asia/Hong_Kong',hour12:false}); }
function flashStatus(){
  const el = document.getElementById('status');
  el.classList.remove('flash'); void el.offsetWidth; el.classList.add('flash');
}
function updateStatus(){
  const now = Math.floor(Date.now()/1000);
  const el = document.getElementById('status');
  if(!lastTs){ el.textContent = 'no data'; el.className = 'stale'; return; }
  const age = now - lastTs;
  const nextBar = (Math.floor(lastTs/180)+1)*180;
  const toNext = nextBar + 8 - now;   // allow ~8s writer delay after bar close
  const cls = age < 420 ? 'live' : 'stale';
  let msg = `${cls==='live'?'live':'stale'} · last bar ${hktLabel(lastTs)} HKT`;
  if(cls==='live'){
    msg += toNext > 0 ? ` · next bar in ~${toNext}s` : ' · waiting for new bar…';
  } else {
    msg += ` (${Math.round(age/60)}m old)`;
  }
  msg += ` · checked ${fmtClock(now)}`;
  el.textContent = msg; el.className = cls;
}

async function main(){
  buildChart();
  await loadExperiments();
  await fullLoad();
  document.getElementById('exp').addEventListener('change', e=>{ curExp=e.target.value; fullLoad(); });
  document.getElementById('range').addEventListener('change', ()=> fullLoad());
  document.getElementById('chipx').addEventListener('click', ()=> selectSignal(null));
  pollTimer = setInterval(poll, 10000);
  setInterval(updateStatus, 1000);
  setInterval(pollPosition, 15000);
  setInterval(fetchTrades, 60000);
  pollPosition();
}
main();
</script>
</body>
</html>
"""


def list_experiments():
    out = []
    if not EXP_DIR.is_dir():
        return out
    for d in sorted(EXP_DIR.iterdir()):
        if not d.is_dir():
            continue
        cfg_file = d / "experiment_config.json"
        name = ""
        archived = False
        if cfg_file.exists():
            try:
                cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
                name = cfg.get("experiment_name") or cfg.get("name") or ""
                archived = bool(cfg.get("archived"))
            except Exception:
                pass
        files = sorted(glob.glob(str(d / "kc_*.jsonl")), key=os.path.getmtime, reverse=True)
        if not files or archived:
            continue
        mtime = os.path.getmtime(files[0])
        active = (datetime.now().timestamp() - mtime) < 6 * 3600
        out.append({"id": d.name, "name": name, "active": active, "last_write": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()})
    out.sort(key=lambda e: (not e["active"], e["last_write"]), reverse=False)
    # active first, then most recent
    out.sort(key=lambda e: e["last_write"], reverse=True)
    out.sort(key=lambda e: not e["active"])
    return out


TS_RE = re.compile(r'"timestamp_utc":\s*"([^"]+)"')


def read_bars(exp_id, since_ts=None, hours=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", exp_id or ""):
        return None
    exp_path = EXP_DIR / exp_id
    if not exp_path.is_dir():
        return None
    files = sorted(glob.glob(str(exp_path / "kc_*.jsonl")), key=os.path.getmtime)
    # hours=0 or >48 -> read all files; otherwise newest 2 weekly files suffice
    if hours is not None and (float(hours) == 0 or float(hours) > 48):
        pass
    else:
        files = files[-2:]
    bars = []
    signals = []
    seen_ts = set()  # weekly files can overlap on reconnects -> duplicate bars break the chart lib
    cutoff = None
    if hours and float(hours) > 0:
        cutoff = datetime.now(timezone.utc).timestamp() - float(hours) * 3600
    for fp in files:
        try:
            with open(fp, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    m = TS_RE.search(line)
                    if not m:
                        continue
                    try:
                        ts = datetime.fromisoformat(m.group(1)).timestamp()
                    except Exception:
                        continue
                    if since_ts and ts <= since_ts:
                        continue
                    if cutoff and ts < cutoff:
                        continue
                    if ts in seen_ts:
                        continue
                    seen_ts.add(ts)
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if rec.get("signal"):
                        signals.append(rec)
                    bars.append(rec)
        except Exception:
            continue
    return {"bars": bars, "signals": signals}


# ---------- live broker state (positions / working orders / price) ----------
_ig_lock = threading.Lock()
_ig_clients = {}          # account_name -> IGRestClient
_pos_cache = {}          # account_name -> (epoch, payload)
_trades_cache = {}       # account_name -> (epoch, payload)
POS_CACHE_TTL = 15       # seconds
TRADES_CACHE_TTL = 60    # seconds
TRADES_LOOKBACK_DAYS = 8


def _get_ig_client(account_name):
    client = _ig_clients.get(account_name)
    if client is None:
        from src.account_resolver import resolve_credentials
        from src.ig_rest_client import IGRestClient
        creds = resolve_credentials(account_name=account_name, paper_trading=True)
        client = IGRestClient(creds)
        client.login()
        _ig_clients[account_name] = client
    return client


def _account_for_exp(exp_id):
    cfg_file = EXP_DIR / exp_id / "experiment_config.json"
    try:
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        return cfg.get("account_name")
    except Exception:
        return None


def _parse_pnl(val) -> float:
    m = re.search(r"[-+]?\d+\.?\d*", str(val))
    return float(m.group()) if m else 0.0


def _nan_to_none(val):
    """pandas NaN -> None (NaN is truthy and breaks json consumers)."""
    try:
        if val is None or val != val:  # noqa: PLR0124 (NaN != NaN)
            return None
    except Exception:
        return None
    return val


def _parse_ts(val):
    if not val:
        return None
    try:
        t = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return t.timestamp()
    except Exception:
        return None


def fetch_broker_state(exp_id):
    """Live position + working-order TP/SL + bid/offer for the experiment's account."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", exp_id or ""):
        return {"ok": False, "error": "bad experiment"}
    account = _account_for_exp(exp_id)
    if not account:
        return {"ok": False, "error": "no account_name in experiment config"}
    with _ig_lock:
        cached = _pos_cache.get(account)
        if cached and time.time() - cached[0] < POS_CACHE_TTL:
            return cached[1]
        try:
            client = _get_ig_client(account)
            positions = client.get_open_positions().get("positions", [])
            orders = client.get_working_orders().get("workingOrders", [])
            price = {}
            try:
                price = client.fetch_current_price(EPIC)
            except Exception:
                pass
        except Exception as e:
            payload = {"ok": False, "error": str(e), "fetched_at": datetime.now(timezone.utc).isoformat()}
            _pos_cache[account] = (time.time(), payload)
            return payload

    pos = None
    tp = sl = None
    for rec in positions:
        p = rec.get("position", rec)
        m = rec.get("market", rec)
        epic = m.get("epic") or p.get("epic") or ""
        if "DOW" in str(epic):
            pos = {
                "deal_id": p.get("dealId"),
                "direction": p.get("direction"),
                "size": p.get("size"),
                "level": p.get("level"),
            }
            # dyn runner trails exits as attached position levels
            tp = p.get("limitLevel")
            sl = p.get("stopLevel")
            break
    if pos and (tp is None or sl is None):
        # fallback: separate working orders opposite to position direction
        opp = "SELL" if pos["direction"] == "BUY" else "BUY"
        for o in orders:
            wod = o.get("workingOrderData", {})
            md = o.get("marketData", {})
            if "DOW" not in str(wod.get("epic", md.get("epic", ""))):
                continue
            if wod.get("direction") != opp:
                continue
            otype = str(wod.get("orderType", "")).upper()
            lvl = wod.get("orderLevel")
            if lvl is None:
                continue
            if otype == "LIMIT" and tp is None:
                tp = lvl
            elif otype == "STOP" and sl is None:
                sl = lvl
    # all DOW working orders for the pending-orders panel
    order_list = []
    for o in orders:
        wod = o.get("workingOrderData", {})
        md = o.get("marketData", {})
        if "DOW" not in str(wod.get("epic", md.get("epic", ""))):
            continue
        order_list.append({
            "deal_id": wod.get("dealId"),
            "direction": wod.get("direction"),
            "type": wod.get("orderType"),
            "level": wod.get("orderLevel"),
            "stop_distance": wod.get("stopDistance"),
            "limit_distance": wod.get("limitDistance"),
            "created_utc": wod.get("createdDateUTC") or wod.get("createdDateUtc"),
        })
    payload = {
        "ok": True,
        "account": account,
        "position": pos,
        "tp": tp,
        "sl": sl,
        "orders": order_list,
        "bid": price.get("bid"),
        "offer": price.get("offer"),
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    _pos_cache[account] = (time.time(), payload)
    return payload


def fetch_trades(exp_id):
    """Closed DEAL transactions (entry/exit/pnl) for the experiment's account."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", exp_id or ""):
        return {"ok": False, "error": "bad experiment"}
    account = _account_for_exp(exp_id)
    if not account:
        return {"ok": False, "error": "no account_name in experiment config"}
    with _ig_lock:
        cached = _trades_cache.get(account)
        if cached and time.time() - cached[0] < TRADES_CACHE_TTL:
            return cached[1]
        try:
            import pandas as pd
            client = _get_ig_client(account)
            now = datetime.now(timezone.utc)
            from_date = (now - timedelta(days=TRADES_LOOKBACK_DAYS)).date().isoformat()
            to_date = (now + timedelta(days=1)).date().isoformat()
            def _fetch_frames():
                frames = []
                for page in range(1, 11):
                    df = client.ig_service.fetch_transaction_history(
                        trans_type="ALL", from_date=from_date, to_date=to_date,
                        page_size=50, page_number=page,
                    )
                    if df is None or len(df) == 0:
                        break
                    frames.append(df)
                    if len(df) < 50:
                        break
                return frames

            try:
                frames = _fetch_frames()
            except Exception:
                # stale/expired session (trading_ig raises TokenInvalidException
                # with an EMPTY message) — force fresh login and retry once
                client._force_relogin()
                frames = _fetch_frames()
            txs = []
            if frames:
                txs = pd.concat(frames).drop_duplicates(subset=["reference"]).to_dict("records")
            trades = []
            for t in txs:
                if t.get("transactionType") != "DEAL":
                    continue
                t = {k: _nan_to_none(v) for k, v in t.items()}
                size = str(t.get("size") or "")
                # txn history has no direction field; signed size encodes it
                direction = t.get("direction") or ("BUY" if size.startswith("+") else "SELL")
                open_level = t.get("openLevel")
                close_level = t.get("closeLevel")
                trades.append({
                    "open_ts": _parse_ts(t.get("openDateUtc")),
                    "close_ts": _parse_ts(t.get("dateUtc")),
                    "open_level": float(open_level) if open_level not in (None, "") else None,
                    "close_level": float(close_level) if close_level not in (None, "") else None,
                    "direction": direction,
                    "size": t.get("size"),
                    "pnl": _parse_pnl(t.get("profitAndLoss", 0)),
                    "reference": t.get("reference"),
                })
            trades.sort(key=lambda x: x.get("close_ts") or 0)
            payload = {"ok": True, "account": account, "trades": trades,
                       "fetched_at": datetime.now(timezone.utc).isoformat()}
        except Exception as e:
            payload = {"ok": False, "error": f"{type(e).__name__}: {e}",
                       "fetched_at": datetime.now(timezone.utc).isoformat()}
        _trades_cache[account] = (time.time(), payload)
        return payload


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/" or u.path == "/index.html":
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif u.path == "/api/experiments":
            self._send(200, dumps_compact(list_experiments()))
        elif u.path == "/api/position":
            exp = (q.get("exp") or [""])[0]
            self._send(200, dumps_compact(fetch_broker_state(exp)))
        elif u.path == "/api/trades":
            exp = (q.get("exp") or [""])[0]
            self._send(200, dumps_compact(fetch_trades(exp)))
        elif u.path == "/api/bars":
            exp = (q.get("exp") or [""])[0]
            since = (q.get("since_ts") or [None])[0]
            hours = (q.get("hours") or [None])[0]
            data = read_bars(exp, since_ts=float(since) if since else None,
                             hours=float(hours) if hours else None)
            if data is None:
                self._send(404, '{"error":"unknown experiment"}')
            else:
                self._send(200, dumps_compact(data))
        else:
            self._send(404, '{"error":"not found"}')


def dumps_compact(obj):
    return json.dumps(obj, separators=(",", ":"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--host", default="0.0.0.0")
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"KC live chart: http://localhost:{args.port}/  (LAN: http://<this-pc>:{args.port}/)")
    srv.serve_forever()


if __name__ == "__main__":
    main()
