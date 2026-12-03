# Plan-Drift Homebrew formula.
# At release: publish the v0.2.0 tarball, then fill in sha256 with
#   shasum -a 256 plan-drift-0.2.0.tar.gz
class PlanDrift < Formula
  desc "Check AI agent diffs against the approved plan"
  homepage "https://github.com/sENZ5hFx/plan-drift"
  url "https://github.com/sENZ5hFx/plan-drift/archive/refs/tags/v0.2.0.tar.gz"
  # 9b0117d3624b2e334683c0eca94107b0c6e4b8fa01b3d1bfb0ece2eeae1748da: replace with the release tarball checksum.
  sha256 "9b0117d3624b2e334683c0eca94107b0c6e4b8fa01b3d1bfb0ece2eeae1748da"
  license "BUSL-1.1"

  depends_on "python@3.12"

  def install
    libexec.install "plan_drift.py"
    (bin/"plan-drift").write <<~EOS
      #!/bin/sh
      exec "#{Formula["python@3.12"].opt_bin}/python3" "#{libexec}/plan_drift.py" "$@"
    EOS
    chmod 0755, bin/"plan-drift"
  end

  test do
    assert_match "plan", shell_output("#{bin}/plan-drift --help")
  end
end
