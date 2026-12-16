from paperlens.images.image_checks import detect_duplicate_images
from paperlens.images.image_report import image_report
from paperlens.images.item_review import ImageWorkspace as Workspace
from paperlens.pdf.item_review import review_id
from paperlens.pdf.parser import parse_paper
from paperlens.pdf.workspace import ReviewEdit, RevisionRequest


def test_empty_report_mode_counts_and_no_false_embedded_claim(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="report_scope")
    workspace = Workspace(tmp_path)
    for advanced in (False, True):
        result = detect_duplicate_images(workspace, bundle, advanced=advanced)
        html = image_report(workspace, bundle, result)
        assert "已检查 0 处图像" in html
        assert f"未完成检查记录 {len(bundle.images)} 条" in html
        assert "本报告嵌入 0 张候选证据图片" in html
        assert "未发现候选不代表论文无异常" in html
        assert ("检测模式：扩展检查（含基础检查）" in html) == advanced
        assert ("本报告未启用扩展检查" in html) != advanced
        for item in bundle.images:
            assert item.image_id in html


def test_child_can_be_reviewed_without_confirming_parent_or_siblings(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="child_review")
    workspace = Workspace(tmp_path)
    children = [item for item in bundle.images if item.parent_image_id]
    child = children[0]
    before = detect_duplicate_images(workspace, bundle)
    assert child.image_id in {item["image_id"] for item in before["skipped"]}
    saved = workspace.save(
        bundle.run_id,
        RevisionRequest(
            base_revision=bundle.bundle_revision,
            actor="子图核对测试",
            reviews=[ReviewEdit(target_id=review_id(child), needs_review=False)],
        ),
    )
    restored = workspace.load(bundle.run_id)
    result = detect_duplicate_images(workspace, restored)
    assert not saved.confirmed
    assert result["checked_image_records"] == 1
    assert child.image_id not in {item["image_id"] for item in result["skipped"]}
    assert all(item.reviewed_at is None for item in restored.images if item.image_id != child.image_id)
    pending = workspace.save(
        bundle.run_id,
        RevisionRequest(
            base_revision=restored.bundle_revision,
            actor="重新核对",
            reviews=[ReviewEdit(target_id=child.image_id, needs_review=True)],
        ),
    )
    assert next(item for item in pending.images if item.image_id == child.image_id).needs_review
