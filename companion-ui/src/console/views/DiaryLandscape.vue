<template>
  <svg class="dy-landscape" viewBox="0 0 280 100" aria-hidden="true" focusable="false" fill="currentColor">
    <circle class="sun" cx="173" cy="35" r="22" fill="#c06340" opacity=".82" />
    <g class="moon" fill="#edc17d">
      <path d="M163 14a21 21 0 1 0 29 26 23 23 0 0 1-29-26" />
      <path d="m112 16 1.4 4.6L118 22l-4.6 1.4L112 28l-1.4-4.6L106 22l4.6-1.4Z" />
      <circle cx="143" cy="9" r="1.2" /><circle cx="212" cy="26" r="1.3" /><circle cx="86" cy="34" r="1" />
    </g>
    <path opacity=".22" d="M10 74 61 55l17 1 21-8 9 2 18-7 19 7 12-2 22 9 47-19 10 3 38-14v47Z" />
    <path opacity=".38" d="M0 74 42 60l9 2 15-6 14 5 21-2 25 7 16-3 20 2 40-16 11 2 19-8 8 1 34-8v39Z" />
    <path opacity=".62" d="m99 76 26-5 24 1 23-5 8 2 26-10 21-2 38-16 15 28-19 7Z" />
    <path d="m3 65 24-7 11 1 17-6 11 2 18 8 8-1 37 14-96 1Z" opacity=".7" />
    <g stroke="currentColor" stroke-width="1" fill="none" stroke-linecap="round" opacity=".57">
      <path d="M62 82h46m-15 5h32m-6-8h44m-20 6h20m-30 7h18m-97-3h26m70-8h9m28 3h20m-6 6h44" />
      <path class="sun" d="M80 25q4-1 7 3 1-4 7-6m3 9q4 0 6 3 1-3 6-4M64 35q3 0 5 2 2-3 6-3" />
      <path stroke="var(--accent-gold)" d="M164 78h22m-18 3h13m-9 3h7m-14 4h15m-7 3h5" />
    </g>
    <path d="m164 77 21-4 9-6 9 1 27-12 14 2 36-11v31l-45 4-33-5Z" />
    <path v-for="(x, i) in [202,213,224,231,245,257,267]" :key="x"
      :transform="'translate('+x+' '+(68-i*2)+') scale('+[.42,.64,.77,.5,.89,1.2,.9][i]+')'"
      d="M-1 2V-6l-9 2 6-8-4 1 6-8-4 1 6-15 5 15-3-1 6 8-4-1 6 8-9-2v8Z" />
  </svg>
</template>

<style scoped>
.dy-landscape {
  flex: 0 1 auto;
  min-width: 0;
  width: min(30%, 220px);
  align-self: flex-end;
  margin-bottom: -6px;
  color: #8299b7;
  mask-image: linear-gradient(90deg, transparent, #000 25%, #000 79%, transparent);
}
.sun { display: none; }
:is([data-theme="light"]) .dy-landscape { color: #456966; }
:is([data-theme="light"]) .sun { display: block; }
:is([data-theme="light"]) .moon { display: none; }
</style>