import Markdown, { type Options } from "react-markdown";
import rehypeKatex from "rehype-katex";
import "katex/dist/katex.min.css";

const plugins = [rehypeKatex];

export default function MathMarkdown(props: Options) {
  return <Markdown {...props} rehypePlugins={plugins} />;
}
