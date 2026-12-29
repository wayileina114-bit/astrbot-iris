import { defineAsyncComponent, defineComponent, h } from "vue";
import { enableKatex, enableMermaid, setCustomComponents } from "markstream-vue";
import "markstream-vue/index.css";
import "katex/dist/katex.min.css";
import HtmlGenUiNode from "@/components/chat/message_list_comps/HtmlGenUiNode.vue";
import RefNode from "@/components/chat/message_list_comps/RefNode.vue";
import ThreadNode from "@/components/chat/message_list_comps/ThreadNode.vue";

const PlainCodeBlockFallback = defineComponent({
  name: "PlainCodeBlockFallback",
  inheritAttrs: false,
  props: {
    node: {
      type: Object as () => Record<string, unknown>,
      default: () => ({}),
    },
  },
  setup(props) {
    return () => {
      const code = String(props.node?.code ?? props.node?.raw ?? "");
      return h(
        "pre",
        {
          class: "shiki shiki-fallback chat-code-block-fallback",
          style:
            "margin:0;padding:12px 14px;border-radius:8px;overflow:auto;font-family:var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace);font-size:13px;line-height:1.5;user-select:text;",
        },
        [h("code", code)],
      );
    };
  },
});

const LazyThemeAwareMarkdownCodeBlock = defineAsyncComponent({
  loader: () =>
    import("@/components/shared/ThemeAwareMarkdownCodeBlock.vue"),
  loadingComponent: PlainCodeBlockFallback,
  delay: 0,
});

export const CHAT_MARKDOWN_CUSTOM_TAGS: string[] = ["ref", "html-genui"];

let chatMarkdownFeaturesInitialized = false;

export function registerChatMarkdownComponents() {
  if (!chatMarkdownFeaturesInitialized) {
    enableKatex();
    enableMermaid();
    chatMarkdownFeaturesInitialized = true;
  }
  setCustomComponents("chat-message", {
    ref: RefNode,
    thread: ThreadNode,
    "html-genui": HtmlGenUiNode,
    code_block: LazyThemeAwareMarkdownCodeBlock,
  });
}
