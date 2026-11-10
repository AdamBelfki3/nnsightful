from abc import abstractmethod
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Optional, Sequence

from pydantic import BaseModel, model_validator

if TYPE_CHECKING:
    import torch
    from nnterp import StandardizedTransformer
    from transformers import PreTrainedTokenizerBase


class ToolData(BaseModel):
    """Abstract base for nnsightful tool output data.

    Each subclass also owns its tool's result formatting: a ``format``
    classmethod turning the tool's tensors into an instance of the class. It
    runs inside the tool's trace (server-side on NDIF), and the instance is
    what gets saved and sent back. Torch is imported only inside those
    methods, so reading or displaying the data does not need it.
    """

    @classmethod
    @abstractmethod
    def format(cls, *args, **kwargs) -> "ToolData":
        """Format a tool run's tensors into an instance of the class."""
        ...

    @abstractmethod
    def display(self, **kwargs):
        """Display a visualization of the data."""
        ...


class ToolChoice(BaseModel):
    """One value a :class:`ToolOption` takes.

    Attributes:
        value: The value passed for the option.
        label: What a control calls it.
        description: What a run does with it, for a tooltip or a note.
    """

    value: str
    label: str
    description: str = ""


class ToolOption(BaseModel):
    """A keyword argument of a tool that takes one of a few named values.

    A tool declares the options it takes beyond its base arguments as its
    ``OPTIONS`` (see :class:`~nnsightful.tools._base.Tool`), which is all an
    interface needs to offer them: ``tool.options(model)`` lists those of the
    tool's implementation for a model.

    Attributes:
        name: The keyword argument.
        label: What the option is called.
        choices: The values it takes, in the order they are offered.
        default: The value a call without the argument runs with.
    """

    name: str
    label: str
    choices: list[ToolChoice]
    default: str

    @model_validator(mode="after")
    def _default_is_a_choice(self) -> "ToolOption":
        self.check(self.default)
        return self

    @property
    def values(self) -> tuple[str, ...]:
        """The values the option takes."""
        return tuple(choice.value for choice in self.choices)

    def check(self, value: Any) -> str:
        """``value`` if it is one of the option's.

        Raises:
            ValueError: if it is not.
        """
        if value not in self.values:
            raise ValueError(f"{self.name}={value!r} is not one of {self.values}.")
        return value


class PlotSection(BaseModel):
    """A named span of a tool's layer axis, which its chart marks.

    A model whose layers come in named groups gives them as its ``sections``
    (as :class:`~nnsightful.tools.looped.LoopedTransformer` does), and the
    lens and patching data of such a model carry them (:meth:`of`).

    Attributes:
        start: The first layer index the section covers.
        end: The last one, inclusive.
        label: The name shown for the section.
        dividers: Layer indices inside the section where a part of it begins,
            each marked by a faint line or a break.
    """

    start: int
    end: int
    label: str | None = None
    dividers: list[int] = []

    @staticmethod
    def of(model: Any) -> "list[PlotSection] | None":
        """The sections of a model's layer axis, or ``None`` for one that names none."""
        return getattr(model, "sections", None) or None


class LogitLensMeta(BaseModel):
    version: int = 2
    timestamp: str
    model: str


class _LensData(ToolData):
    """Formatting shared by :class:`LogitLensData` and :class:`JLensData`."""

    @staticmethod
    def _format_lens(
        logits: "torch.Tensor",
        model: "StandardizedTransformer",
        top_k: int = 5,
        include_entropy: bool = True,
    ) -> dict[str, Any]:
        """Format ``[layer, pos, vocab]`` lens logits into the lens fields.

        Returns ``meta``, ``layers``, ``tracked``, ``topk`` and ``entropy``
        (``None`` unless ``include_entropy``), covering the tensor's positions
        in order.

        Overwrites ``logits`` in place (probabilities, then ``p * log p``) so
        no second tensor of this size is allocated. Top-k is ranked on the
        logits; softmax runs per layer with ``dtype`` pinned, since NDIF's
        autocast would otherwise return it in float32.
        """
        import torch
        import torch.nn.functional as F

        tokenizer = model.tokenizer
        _, top_indices = torch.topk(logits, k=top_k, dim=-1)  # [layer, pos, k]

        probs = logits
        for layer_probs in probs:
            layer_probs.copy_(F.softmax(layer_probs, dim=-1, dtype=layer_probs.dtype))

        topk = [
            [
                tokenizer.batch_decode(torch.tensor(pos).unsqueeze(dim=1))
                for pos in layer
            ]
            for layer in top_indices.tolist()
        ]

        unique_indices = [
            torch.unique(top_indices[:, pi, :].flatten(), sorted=False).tolist()
            for pi in range(top_indices.shape[1])
        ]
        tracked_probs = probs.permute(1, 2, 0)  # [pos, vocab, layer]
        tracked = [
            {
                tokenizer.decode(token): torch.round(
                    tracked_probs[pos_idx][token].float(), decimals=3
                ).tolist()
                for token in pos
            }
            for pos_idx, pos in enumerate(unique_indices)
        ]

        if include_entropy:
            # [layer, pos]
            entropy = -probs.xlogy_(probs).sum(dim=-1, dtype=torch.float32)
            entropy = torch.round(entropy, decimals=3).tolist()
        else:
            entropy = None

        return {
            "meta": {"version": 2, "timestamp": "3h", "model": model.repo_id},
            "layers": list(range(model.num_layers)),
            "tracked": tracked,
            "topk": topk,
            "entropy": entropy,
        }


class LogitLensData(_LensData):
    meta: LogitLensMeta
    layers: list[int]
    input: list[str]  # Input tokens as strings (always dense, all tokens)
    positions: list[int] | None = None  # Computed position indices; None = all
    tracked: list[dict[str, list[float]]]  # Per-position: token -> trajectory
    topk: list[list[list[str]]]  # [layer][position] -> list of selected tokens
    entropy: list[list[float]] | None = None  # Optional: [layer][position] -> entropy
    sections: list[PlotSection] | None = None  # Spans of the layer axis to mark

    @classmethod
    def format(
        cls,
        logits: "torch.Tensor",
        model: "StandardizedTransformer",
        prompt: str,
        positions: list[int] | None = None,
        top_k: int = 5,
        include_entropy: bool = True,
    ) -> "LogitLensData":
        """Build the logit-lens data from ``[layer, pos, vocab]`` logits.

        ``logits`` holds the rows of ``positions`` (absolute, sorted prompt
        indices; ``None`` for every position) — exactly what
        ``logit_lens(..., raw=True)`` returns, so formatting that output
        with the same arguments gives the non-raw result (move it back to the
        model's device first: the raw tensor is on the CPU, whose reductions
        can round an entropy differently). ``logits`` is overwritten in place
        (see :meth:`_LensData._format_lens`).
        """
        input_tokens = [
            str(model.tokenizer.decode(token))
            for token in model.tokenizer.encode(prompt)
        ]
        if positions is None:
            positions = list(range(len(input_tokens)))

        lens = cls._format_lens(logits, model, top_k, include_entropy)
        return cls(
            input=input_tokens,
            positions=positions,
            sections=PlotSection.of(model),
            **lens,
        )

    def display(self, **kwargs):
        from nnsightful.viz import display_logit_lens

        return display_logit_lens(self, **kwargs)


class JLensMeta(BaseModel):
    version: int = 2
    timestamp: str
    model: str


class JLensData(_LensData):
    meta: JLensMeta
    layers: list[int]
    input: list[str]  # Input tokens as strings (always dense, all tokens)
    completion: list[str] | None = None
    positions: list[int] | None = None  # Computed position indices; None = all
    tracked: list[dict[str, list[float]]]  # Per-position: token -> trajectory
    topk: list[list[list[str]]]  # [layer][position] -> list of selected tokens
    entropy: list[list[float]] | None = None  # Optional: [layer][position] -> entropy

    @classmethod
    def format(
        cls,
        logits: "torch.Tensor | Sequence[torch.Tensor]",
        model: "StandardizedTransformer",
        prompt: str,
        token_ids: list[int] | None = None,
        positions: list[int] | None = None,
        top_k: int = 5,
        include_entropy: bool = True,
    ) -> "JLensData":
        """Build the j-lens data from ``[layer, pos, vocab]`` logits.

        ``logits`` is either one tensor per generation step (the prefill pass's
        rows, then one row per decode step) or those steps concatenated along
        the position axis, as ``j_lens(..., raw=True)`` returns them
        (on the CPU; as for :meth:`LogitLensData.format`, move it to the
        model's device for the non-raw result). Each is formatted and
        overwritten in place (see :meth:`_LensData._format_lens`) and the
        steps' rows are merged, so taking the steps one at a time needs no
        concatenated copy.

        ``positions`` are the selected *prompt* positions (absolute, sorted;
        ``None`` for all); the rows after them are generated positions, and
        the result's ``positions`` lists both (``None`` when ``positions`` is
        ``None``). ``token_ids`` is the generated sequence (prompt first) that
        labels ``input`` and ``completion``; it defaults to the prompt's own
        tokens, which suffices when there are no generated rows
        (``max_new_tokens=1``).
        """
        import torch

        steps = [logits] if isinstance(logits, torch.Tensor) else logits
        prompt_ids = model.tokenizer.encode(prompt)
        prompt_len = len(prompt_ids)
        if token_ids is None:
            token_ids = prompt_ids

        n_rows = sum(step.shape[1] for step in steps)
        n_prompt_rows = prompt_len if positions is None else len(positions)
        seq_len = prompt_len + n_rows - n_prompt_rows

        lens = None
        for step_logits in steps:
            step = cls._format_lens(step_logits, model, top_k, include_entropy)
            if lens is None:
                lens = step
                continue
            lens["tracked"].extend(step["tracked"])
            for layer_topk, step_topk in zip(lens["topk"], step["topk"]):
                layer_topk.extend(step_topk)
            if lens["entropy"] is not None:
                for layer_ent, step_ent in zip(lens["entropy"], step["entropy"]):
                    layer_ent.extend(step_ent)

        tokens = [str(model.tokenizer.decode(token)) for token in token_ids[:seq_len]]
        return cls(
            input=tokens[:prompt_len],
            completion=tokens[prompt_len:],
            positions=(
                None
                if positions is None
                else positions + list(range(prompt_len, seq_len))
            ),
            **lens,
        )

    def display(self, **kwargs):
        from nnsightful.viz import display_j_lens

        return display_j_lens(self, **kwargs)


class ActivationPatchingData(ToolData):
    lines: list[list[float]]  # [token][layer] probabilities
    ranks: list[list[int]]  # [token][layer] ranks
    prob_diffs: list[list[float]]  # [token][layer] prob diffs
    tokenLabels: list[str]  # Token text labels for each line
    sections: list[PlotSection] | None = None  # Spans of the layer axis to mark

    @classmethod
    def format(
        cls,
        src_pred: "torch.Tensor",
        clean_pred: "torch.Tensor",
        patched_logits: "Sequence[torch.Tensor]",
        clean_probs: "torch.Tensor",
        tokenizer: "PreTrainedTokenizerBase",
        sections: "Sequence[PlotSection] | None" = None,
    ) -> "ActivationPatchingData":
        """Build the activation-patching data.

        Takes the source and clean runs' predicted token ids, the patched
        run's last-position logits (one ``[vocab]`` tensor per patched layer)
        and the clean run's probabilities — the pieces
        ``activation_patching(..., raw=True)`` returns, so
        ``format(**raw)`` gives the non-raw result.

        The tokens are the source and clean predictions, then the union of
        every layer's top 10 ordered by total rank across layers. For each,
        ``lines``, ``ranks`` and ``prob_diffs`` (relative to the clean run)
        give its per-layer probability, exact rank and probability change.
        ``sections`` are the spans of the layer axis a plot of the data marks,
        for a model whose layers come in named groups.
        """
        import torch
        import torch.nn.functional as F

        # [L, V]
        patched_logits = torch.stack([t.detach() for t in patched_logits], dim=0)
        patched_probs = F.softmax(patched_logits, dim=-1)
        L, V = patched_probs.shape
        dev = patched_probs.device

        topk_idx = patched_probs.topk(k=10, dim=1).indices  # [L, 10]
        cand = torch.unique(topk_idx.flatten())  # [K]
        cand = cand[(cand != src_pred.item()) & (cand != clean_pred.item())]
        fixed = torch.tensor([src_pred, clean_pred], device=dev, dtype=cand.dtype)
        token_ids = torch.cat([fixed, cand], dim=0)  # [T]

        probs_mat = patched_probs.index_select(1, token_ids)  # [L, T]

        sorted_idx = patched_probs.argsort(dim=1, descending=True)
        inv_rank = torch.empty_like(sorted_idx)
        arange_V = torch.arange(V, device=dev).expand(L, V)
        inv_rank.scatter_(1, sorted_idx, arange_V)
        ranks_mat = inv_rank.index_select(1, token_ids)  # [L, T]

        clean_probs = clean_probs.to(token_ids.device)
        clean_probs_T = clean_probs.index_select(0, token_ids)
        prob_diff_mat = probs_mat - clean_probs_T.unsqueeze(0)

        total_rank = ranks_mat.sum(dim=0)  # [T]
        rem_order = torch.argsort(total_rank[2:]) + 2
        order = torch.cat([torch.tensor([0, 1], device=dev), rem_order], dim=0)

        token_ids = token_ids[order]
        probs_mat = probs_mat[:, order]
        ranks_mat = ranks_mat[:, order]
        prob_diff_mat = prob_diff_mat[:, order]

        probabilities = [
            [round(p, 4) for p in row] for row in probs_mat.transpose(0, 1).tolist()
        ]
        ranks = ranks_mat.transpose(0, 1).tolist()
        prob_diffs = [
            [round(d, 4) for d in row] for row in prob_diff_mat.transpose(0, 1).tolist()
        ]
        labels = [tokenizer.decode(int(tid)) for tid in token_ids]

        return cls(
            lines=probabilities,
            ranks=ranks,
            prob_diffs=prob_diffs,
            tokenLabels=labels,
            sections=list(sections) if sections else None,
        )

    def display(self, tokens: list[int] | None = None, return_html: bool = False, **kwargs):
        from nnsightful.viz import display_activation_patching

        data = self.model_dump()
        n = len(self.lines)
        selected = tokens if tokens is not None else list(range(min(2, n)))
        selected = [i for i in selected if i < n]
        options = kwargs.pop("options", {}) or {}
        options["selectedTokens"] = selected
        return display_activation_patching(
            data, options=options, return_html=return_html, **kwargs
        )


class GenerationData(ToolData):
    input_ids: list[int]  # The prompt the model saw (chat template applied)
    completion_ids: list[int]  # Generated tokens, without the stop token
    completion: list[str]  # Each generated token decoded on its own
    text: str  # The completion decoded as a continuation of the prompt
    finish_reason: Literal["stop", "length"]  # A stop token, or max_new_tokens
    reasoning: Optional[str] = None  # A chat reply's thinking, kept apart from its text

    # gpt-oss's chat format ("harmony"): a reply is messages, each a header
    # naming its channel, then <|message|> and the content. These tokens
    # start or end one.
    HARMONY_BREAKS: ClassVar[tuple[str, ...]] = (
        "<|start|>",
        "<|end|>",
        "<|return|>",
        "<|call|>",
    )

    # Most other thinking models (Qwen3, QwQ, DeepSeek-R1, SmolLM3, Olmo
    # Think) write their reasoning between these tags, before the answer.
    THINK_OPEN: ClassVar[str] = "<think>"
    THINK_CLOSE: ClassVar[str] = "</think>"

    @classmethod
    def format(
        cls,
        model: "StandardizedTransformer",
        token_ids: Sequence[int],
        *,
        n_prompt: int,
        stop_ids: Sequence[int] = (),
        mode: str = "chat",
    ) -> "GenerationData":
        """Build the generation data from ``model.generate``'s whole sequence.

        ``token_ids`` is the prompt's ``n_prompt`` ids followed by the
        generated ones, as ``generate(..., raw=True)["token_ids"]`` holds it.
        The completion is cut at the first of ``stop_ids``. ``text`` is the
        prompt and completion decoded together, minus the prompt's own
        decoding (special tokens skipped), so a leading space survives
        tokenizers that drop it from a lone token; chat mode strips it. A
        chat reply in gpt-oss's format is split by channel instead
        (``harmony_parts``): its analysis is the ``reasoning``, the rest the
        ``text``. Another chat reply that thinks in ``<think>`` tags has its
        thinking split off the same way (``think_parts``).
        """
        tokenizer = model.tokenizer
        prompt_ids = [int(i) for i in token_ids[:n_prompt]]
        new_ids = [int(i) for i in token_ids[n_prompt:]]

        finish_reason = "length"
        stops = set(stop_ids)
        for i, token_id in enumerate(new_ids):
            if token_id in stops:
                new_ids = new_ids[:i]
                finish_reason = "stop"
                break

        harmony = cls.harmony_parts(tokenizer, new_ids) if mode == "chat" else None
        reasoning = None
        if harmony is not None:
            text, reasoning = harmony
        else:
            whole = tokenizer.decode(prompt_ids + new_ids, skip_special_tokens=True)
            head = tokenizer.decode(prompt_ids, skip_special_tokens=True)
            if whole.startswith(head):
                text = whole[len(head) :]
            else:
                text = tokenizer.decode(new_ids, skip_special_tokens=True)
            if mode == "chat":
                opened = head.rstrip().endswith(cls.THINK_OPEN)
                text, reasoning = cls.think_parts(text, opened)

        return cls(
            input_ids=prompt_ids,
            completion_ids=new_ids,
            completion=[str(tokenizer.decode(token_id)) for token_id in new_ids],
            text=text,
            finish_reason=finish_reason,
            reasoning=reasoning,
        )

    @classmethod
    def harmony_parts(
        cls, tokenizer: Any, new_ids: Sequence[int]
    ) -> Optional[tuple[str, Optional[str]]]:
        """A reply in gpt-oss's format, as its text and its reasoning.

        The reply's messages are split at :attr:`HARMONY_BREAKS`; each one's
        channel is the first word after ``<|channel|>`` in its header. The
        ``analysis`` messages are the reasoning (None without one) and the
        others (``final``, and any ``commentary``) the text, each joined by
        blank lines. A message cut off before its ``<|message|>`` is left
        out. None for a tokenizer without the format's tokens, or a reply
        with no message in it.
        """
        vocab = tokenizer.get_added_vocab()
        if "<|channel|>" not in vocab or "<|message|>" not in vocab:
            return None
        breaks = {vocab[token] for token in cls.HARMONY_BREAKS if token in vocab}
        content_start = vocab["<|message|>"]

        messages: list[list[int]] = [[]]
        for token_id in new_ids:
            if token_id in breaks:
                messages.append([])
            else:
                messages[-1].append(int(token_id))
        messages = [ids for ids in messages if content_start in ids]
        if not messages:
            return None

        text: list[str] = []
        reasoning: list[str] = []
        for ids in messages:
            at = ids.index(content_start)
            channel = tokenizer.decode(ids[:at]).partition("<|channel|>")[2].split()
            content = tokenizer.decode(ids[at + 1 :], skip_special_tokens=True).strip()
            if content:
                (reasoning if channel[:1] == ["analysis"] else text).append(content)
        return "\n\n".join(text), "\n\n".join(reasoning) or None

    @classmethod
    def think_parts(cls, text: str, opened: bool) -> tuple[str, Optional[str]]:
        """A chat reply's text and its reasoning, for models that think in tags.

        The reasoning is what comes before ``</think>``, when the reply starts
        with ``<think>`` or its prompt ended with one (``opened``: the
        templates of DeepSeek-R1, QwQ and Olmo Think open it for the model).
        A reply cut off before ``</think>`` is all reasoning. An empty think
        block (Qwen3 with thinking off) is no reasoning, and a reply that
        doesn't start thinking is all text, whatever tags it mentions later.
        Both parts are stripped.
        """
        body = text.lstrip()
        if body.startswith(cls.THINK_OPEN):
            body = body[len(cls.THINK_OPEN) :]
        elif not opened:
            return text.strip(), None
        reasoning, closed, answer = body.partition(cls.THINK_CLOSE)
        return (answer.strip() if closed else ""), reasoning.strip() or None

    def display(self, **kwargs):
        """Print the generated text; a generation has no chart."""
        print(self.text)
