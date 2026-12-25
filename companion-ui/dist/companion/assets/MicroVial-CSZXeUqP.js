import{c as d,d as m,Y as p,a as r,g as i,h as t,n as b,j as o,t as n,i as u,C as f,_ as h}from"./index-CKkMPtu9.js";/**
 * @license @lucide/vue v1.23.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const y=[["circle",{cx:"12",cy:"12",r:"10",key:"1mglay"}],["path",{d:"m16.24 7.76-1.804 5.411a2 2 0 0 1-1.265 1.265L7.76 16.24l1.804-5.411a2 2 0 0 1 1.265-1.265z",key:"9ktpf1"}]],B=d("compass",y);/**
 * @license @lucide/vue v1.23.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const _=[["path",{d:"M5 12h14",key:"1ays0h"}],["path",{d:"M12 5v14",key:"s699le"}]],I=d("plus",_),k={key:0,class:"od-vial-head"},M={class:"od-vial-val mono"},$=["aria-labelledby","aria-label","aria-valuenow"],C={key:1,class:"od-vial-val mono"},N=m({__name:"MicroVial",props:{label:{},ariaLabel:{},value:{},max:{default:1},tone:{default:"cobalt"},suffix:{default:"%"},compact:{type:Boolean,default:!1}},setup(v){const e=v,c=`od-vial-lbl-${p()?.uid??"0"}`,l=r(()=>e.value!==null&&e.value!==void 0&&Number.isFinite(Number(e.value))),s=r(()=>{if(!l.value)return 0;const a=Number(e.value);return Math.max(0,Math.min(100,Math.round(a/e.max*100)))});return(a,g)=>(i(),t("div",{class:b(["od-vial",[`tone-${a.tone}`,{"is-compact":a.compact,"is-empty":!l.value}]])},[a.label?(i(),t("div",k,[o("span",{id:c,class:"od-vial-label"},n(a.label),1),o("span",M,n(l.value?`${s.value}${a.suffix}`:"—"),1)])):u("v-if",!0),o("div",{class:"od-vial-track",role:"progressbar","aria-labelledby":a.label?c:void 0,"aria-label":a.label?void 0:a.ariaLabel||"进度","aria-valuenow":l.value?s.value:void 0,"aria-valuemin":"0","aria-valuemax":"100"},[o("div",{class:"od-vial-fill",style:f({width:`${s.value}%`})},null,4)],8,$),a.label?u("v-if",!0):(i(),t("span",C,n(l.value?`${s.value}${a.suffix}`:"—"),1))],2))}}),L=h(N,[["__scopeId","data-v-6c888750"]]);export{B as C,L as M,I as P};
