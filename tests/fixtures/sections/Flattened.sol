pragma solidity 0.4.25;
contract Safe { uint public x; }
pragma solidity 0.4.25;
contract Later {
    function drain() public { msg.sender.transfer(this.balance); }
}
