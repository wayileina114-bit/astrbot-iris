import{J as t}from"./index-CwbMzEnF.js";import{c as o}from"./createLucideIcon-Dp0FQ6R3.js";const r=t("mobileDrawer",{state:()=>({open:!1}),actions:{SET(e){this.open=e},TOGGLE(){this.open=!this.open}}});/**
 * @license @lucide/vue v1.23.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const i=[["circle",{cx:"12",cy:"12",r:"10",key:"1mglay"}],["path",{d:"m16.24 7.76-1.804 5.411a2 2 0 0 1-1.265 1.265L7.76 16.24l1.804-5.411a2 2 0 0 1 1.265-1.265z",key:"9ktpf1"}]],p=o("compass",i);/**
 * @license @lucide/vue v1.23.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const a=[["rect",{width:"18",height:"18",x:"3",y:"3",rx:"2",key:"afitv7"}],["path",{d:"M9 3v18",key:"fh3hqa"}]],h=o("panel-left",a),l=t("chatHeader",{state:()=>({title:"",subtitle:"",projectId:"",workspaceFilesOpen:!1}),actions:{SET_CONTEXT(e){const s=e.projectId||"";this.projectId!==s&&(this.workspaceFilesOpen=!1),this.title=e.title||"",this.subtitle=e.subtitle||"",this.projectId=s},TOGGLE_WORKSPACE_FILES(){this.projectId&&(this.workspaceFilesOpen=!this.workspaceFilesOpen)},SET_WORKSPACE_FILES_OPEN(e){this.workspaceFilesOpen=!!(e&&this.projectId)},CLEAR_CONTEXT(){this.title="",this.subtitle="",this.projectId="",this.workspaceFilesOpen=!1}}}),d=t("headerContext",{state:()=>({component:null}),actions:{SET_COMPONENT(e){this.component=e}}});export{p as C,h as P,l as a,d as b,r as u};
