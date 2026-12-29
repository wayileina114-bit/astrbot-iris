import{c as i,d as p,a5 as h,a as u,h as t,i as n,l as b,k as o,v as r,j as m,B as y,_ as f}from"./index-Cr1g4qx2.js";/**
 * @license @lucide/vue v1.23.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const k=[["circle",{cx:"12",cy:"12",r:"10",key:"1mglay"}],["path",{d:"m16.24 7.76-1.804 5.411a2 2 0 0 1-1.265 1.265L7.76 16.24l1.804-5.411a2 2 0 0 1 1.265-1.265z",key:"9ktpf1"}]],V=i("compass",k);/**
 * @license @lucide/vue v1.23.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const _=[["path",{d:"M15 3h6v6",key:"1q9fwt"}],["path",{d:"m21 3-7 7",key:"1l2asr"}],["path",{d:"m3 21 7-7",key:"tjx5ai"}],["path",{d:"M9 21H3v-6",key:"wtvkvv"}]],g=i("maximize-2",_);/**
 * @license @lucide/vue v1.23.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const M=[["path",{d:"m14 10 7-7",key:"oa77jy"}],["path",{d:"M20 10h-6V4",key:"mjg0md"}],["path",{d:"m3 21 7-7",key:"tjx5ai"}],["path",{d:"M4 14h6v6",key:"rmj7iw"}]],B=i("minimize-2",M);/**
 * @license @lucide/vue v1.23.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const N=[["path",{d:"M5 12h14",key:"1ays0h"}],["path",{d:"M12 5v14",key:"s699le"}]],I=i("plus",N),$={key:0,class:"od-vial-head"},x={class:"od-vial-val mono"},z=["aria-labelledby","aria-label","aria-valuenow"],j={key:1,class:"od-vial-val mono"},w=p({__name:"MicroVial",props:{label:{},ariaLabel:{},value:{},max:{default:1},tone:{default:"cobalt"},suffix:{default:"%"},compact:{type:Boolean,default:!1}},setup(v){const e=v,c=`od-vial-lbl-${h()?.uid??"0"}`,l=u(()=>{if(e.value===null||e.value===void 0)return!1;const a=Number(e.max);return Number.isFinite(Number(e.value))&&Number.isFinite(a)&&a>0}),s=u(()=>{if(!l.value)return 0;const a=Number(e.value),d=Number(e.max);return Math.max(0,Math.min(100,Math.round(a/d*100)))});return(a,d)=>(t(),n("div",{class:b(["od-vial",[`tone-${a.tone}`,{"is-compact":a.compact,"is-empty":!l.value}]])},[a.label?(t(),n("div",$,[o("span",{id:c,class:"od-vial-label"},r(a.label),1),o("span",x,r(l.value?`${s.value}${a.suffix}`:"—"),1)])):m("v-if",!0),o("div",{class:"od-vial-track",role:"progressbar","aria-labelledby":a.label?c:void 0,"aria-label":a.label?void 0:a.ariaLabel||"进度","aria-valuenow":l.value?s.value:void 0,"aria-valuemin":"0","aria-valuemax":"100"},[o("div",{class:"od-vial-fill",style:y({width:`${s.value}%`})},null,4)],8,z),a.label?m("v-if",!0):(t(),n("span",j,r(l.value?`${s.value}${a.suffix}`:"—"),1))],2))}}),L=f(w,[["__scopeId","data-v-ca664905"]]);export{V as C,B as M,I as P,g as a,L as b};
