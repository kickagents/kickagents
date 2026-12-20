# Homebrew formula for the kickagents/tap tap (github.com/kickagents/homebrew-tap).
# On each release, update `url` and `sha256` (the release's SHA256SUMS) and copy this file to
# Formula/kickagents.rb in the tap repository.
class Kickagents < Formula
  desc "Drive Claude Code, Codex and Cursor from your own Telegram bot"
  homepage "https://kickagents.com"
  url "https://github.com/kickagents/kickagents/releases/download/v0.2.0/kickagents.tar.gz"
  sha256 "81c0250c15ff7ea431e76eb512d9bddfecbe4f214717cc3a640301d7c0006a02"
  license "FSL-1.1-MIT"

  # macOS: python3 comes with the Command Line Tools, which Homebrew itself needs
  on_linux do
    depends_on "python@3.13"
  end

  def install
    libexec.install Dir["*"]
    bin.write_exec_script libexec/"bin/kickagents"
  end

  def caveats
    <<~EOS
      Connect your Telegram bot and start the background service:
        kickagents setup

      Your settings live in ~/kickagents. After `brew upgrade kickagents`, run
      `kickagents setup` again to move the new version there (settings stay).
    EOS
  end

  test do
    assert_match "kickagents setup", shell_output("#{bin}/kickagents --help")
    assert_match "package:", shell_output("#{bin}/kickagents version")
  end
end
