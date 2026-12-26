import{c as v,d as p,Y as b,a as c,g as i,h as t,n as f,j as o,t as n,i as d,C as h,_ as y}from"./index-D6bwZGf1.js";/**
 * @license @lucide/vue v1.23.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const _=[["circle",{cx:"12",cy:"12",r:"10",key:"1mglay"}],["path",{d:"m16.24 7.76-1.804 5.411a2 2 0 0 1-1.265 1.265L7.76 16.24l1.804-5.411a2 2 0 0 1 1.265-1.265z",key:"9ktpf1"}]],x=v("compass",_);/**
 * @license @lucide/vue v1.23.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const k=[["path",{d:"M5 12h14",key:"1ays0h"}],["path",{d:"M12 5v14",key:"s699le"}]],B=v("plus",k),N={key:0,class:"od-vial-head"},M={class:"od-vial-val mono"},$=["aria-labelledby","aria-label","aria-valuenow"],C={key:1,class:"od-vial-val mono"},g=p({__name:"MicroVial",props:{label:{},ariaLabel:{},value:{},max:{default:1},tone:{default:"cobalt"},suffix:{default:"%"},compact:{type:Boolean,default:!1}},setup(m){const e=m,r=`od-vial-lbl-${b()?.uid??"0"}`,l=c(()=>{if(e.value===null||e.value===void 0)return!1;const a=Number(e.max);return Number.isFinite(Number(e.value))&&Number.isFinite(a)&&a>0}),s=c(()=>{if(!l.value)return 0;const a=Number(e.value),u=Number(e.max);return Math.max(0,Math.min(100,Math.round(a/u*100)))});return(a,u)=>(i(),t("div",{class:f(["od-vial",[`tone-${a.tone}`,{"is-compact":a.compact,"is-empty":!l.value}]])},[a.label?(i(),t("div",N,[o("span",{id:r,class:"od-vial-label"},n(a.label),1),o("span",M,n(l.value?`${s.value}${a.suffix}`:"—"),1)])):d("v-if",!0),o("div",{class:"od-vial-track",role:"progressbar","aria-labelledby":a.label?r:void 0,"aria-label":a.label?void 0:a.ariaLabel||"进度","aria-valuenow":l.value?s.value:void 0,"aria-valuemin":"0","aria-valuemax":"100"},[o("div",{class:"od-vial-fill",style:h({width:`${s.value}%`})},null,4)],8,$),a.label?d("v-if",!0):(i(),t("span",C,n(l.value?`${s.value}${a.suffix}`:"—"),1))],2))}}),I=y(g,[["__scopeId","data-v-ca664905"]]);export{x as C,I as M,B as P};
