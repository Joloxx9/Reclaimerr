<script lang="ts">
  // A neutral badge, not the Silo logo: Silo's brand assets are trademarks
  // that are not licensed for reuse.
  let className: string = "";
  export { className as class };
  export let style: string = "";
</script>

<svg
  class={className}
  {style}
  xmlns="http://www.w3.org/2000/svg"
  viewBox="0 0 512 512"
  role="img"
  aria-label="Silo"
>
  <rect width="512" height="512" rx="112" style="fill:#3b4a5c" />
  <text
    x="256"
    y="360"
    text-anchor="middle"
    font-family="ui-sans-serif, system-ui, sans-serif"
    font-size="300"
    font-weight="700"
    style="fill:#fff"
  >
    S
  </text>
</svg>
